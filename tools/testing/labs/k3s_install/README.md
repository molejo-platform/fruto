# Basic Molejo installation on disposable EC2/K3s

This composition builds a clean local revision, creates the existing Registry +
K3s lab, installs Molejo through its native CLI, and removes its temporary
resources. It proves basic installation only. It does not run `alpha-core/v1`,
application deployments, logs/events journeys, publication, Gateway, or EKS tests.

## Inputs and operation

Prepare the [locked lab environment](../README.md#local-development). Docker with
Linux/amd64 build support, Go, Helm and kubectl are required locally in addition
to the [K3s prerequisites](../k3s/README.md). Helm is embedded in `molejoctl` on
the guest; no external Helm installation is needed there.

Supply the existing K3s JSON configuration, including explicit AWS selection,
existing network/IAM/private transport bucket and pinned AL2023/K3s inputs. The
tool does not create shared prerequisites or change instance sizes, permissions
or storage provisioning. PostgreSQL still uses its external image by digest;
this is not an offline installation.

From the Molejo checkout, after explicitly authorizing the AWS cycle:

```sh
tools/testing/molejo-k3s-install.sh cycle --apply \
  --config .local/k3s-inputs.json --run-dir .local/runs/install-001
tools/testing/molejo-k3s-install.sh down --apply \
  --run-dir .local/runs/install-001
```

Every cycle needs a new directory and new lab run ID. `cycle` requires a clean
checkout and creates a private detached Git snapshot of that revision. CLI,
images, charts and guest helpers use that snapshot, so later working-checkout
edits cannot change their source during a long AWS cycle. It builds the
Linux/amd64 CLI and four Molejo images, publishes them through
the private TLS/authenticated Registry tunnel, verifies destination digests,
then packages the two charts with `conformance-bundle`. Version is
`0.0.0-k3s.<first-12-commit-characters>`. Local Docker tags are run-specific and
removed at finalization; shared Docker build caches remain available.

The snapshot root remains 0700. Its tracked source files keep normal Git checkout
modes (0644/0755), because Docker COPY preserves those modes in non-root images.
Private records and transport files continue to use the restrictive lab umask.

Pass `--storage-class <name>` on `cycle` only when selecting an existing class.
Otherwise the CLI resolves the cluster default. Installation uses the guest's
`/etc/rancher/k3s/k3s.yaml`, explicit `default` context and loopback API endpoint.
The EC2 instance identity and `kube-system` UID are observed and checked again
before each command. Kubeconfig and bootstrap credentials remain on the guest.

The order is runtime install, then Control Plane install. Native runtime doctor
and Control Plane readiness/pairing checks determine command success. There are
no additional health rules, credential-printing flags or retrying installation
after an ambiguous result. Normal `cycle` installs once. A separately authorized
acceptance recipe may call the same internal `install_once` function twice before
finalization to characterize this remote path with identical artifacts.

## Private evidence and recovery

`installation.json` records revision, version, file hashes, immutable images,
target identity, per-command requests/results and independent installation and
cleanup outcomes. This is a private operational record, not a public conformance
report or JUnit contract. The existing ownership authority remains in `lab/`.

Directories are private (0700), records 0600, writes atomic and runs locked.
The Ansible SSM transport uses only the existing owned `<instance-id>/` prefixes.
Only nonsecret artifacts/requests traverse S3; raw installer logs stay on the
guest. Compact treated results return through SSM and are validated against the
recorded invocation. SSM Success alone is insufficient. Missing, malformed,
foreign, failed or timed-out results cannot approve installation.

Runtime and Control Plane commands have five- and twenty-minute limits; SSM
execution has a separate completion margin. The full working sequence has a
two-hour limit. Finalization then invokes the parent `down` with independent
bounded cleanup stages. Collection failure does not prevent AWS teardown.

After interruption or host loss, use the composition's `down` with the recorded
directory. No config/target overrides are accepted. Recovery does not require a
clean checkout, build tools, artifacts, reachable guest, or recorded CommandId;
Docker is needed only if owned local image tags remain in the record. AWS
credentials and the parent's cleanup tools are still required. Keep the supplied
transport bucket available until cleanup and any repeated `down` have completed:
the parent must read it to establish object absence. Remove separately managed
temporary prerequisites only after that verification. Recovery removes the
lab without resuming installation. Do not invoke standalone children or remove
the working directory before cleanup is confirmed.

A failed install remains failed even when cleanup passes. Failed cleanup keeps
the ledger for another `down`. A hard kill needs explicit recovery; no cloud TTL
or background supervisor is created. Keep all records under ignored `.local/`;
never upload the whole directory or raw journals/logs to CI.

## Validation

```sh
just lab-check
just script-check
just distribution-test
ANSIBLE_LOCAL_TEMP=/tmp/molejo-install-syntax \
  .local/venvs/aws-lab/bin/ansible-playbook --syntax-check \
  -i node, tools/testing/labs/k3s_install/transfer.yml
```

Local tests characterize command order, identity/checksum fencing, remote exit
codes/timeouts, malformed evidence, durable recovery, concurrency, and cleanup
after failure. They do not establish live AWS or K3s acceptance. A live acceptance
must record its exact revision, initial/repeated install results, repeated down,
and independent resource/object absence checks while preserving supplied
prerequisites and foreign objects. Observation errors never establish absence.

### Recorded acceptance: 2026-09-12

The AWS acceptance passed for source revision
`c575e9d21f9cef772045df7d09d61b44e75a3279`, version
`0.0.0-k3s.c575e9d21f9c`, on the existing AL2023/Linux-amd64 K3s lab profile.
The controller built the CLI, four images and two charts from that revision;
destination digests, guest checksums and target identity were verified.

Runtime and Control Plane installation each passed twice on the same node with
the same artifacts, through four validated native results with exit code 0.
The Console image also passed an automated configuration-readability probe as
UID 65532 before provisioning. The acceptance exposed and corrected a snapshot
umask defect; the preceding failed installation remains recorded as failed.

Automatic teardown and repeated `down` passed. Independent AWS reads confirmed
both instances terminated, both volumes and security groups absent, and all
three temporary parameters removed. Transport prefixes were empty while the
supplied bucket, IAM and a foreign sentinel object remained intact. After those
checks, the separately created acceptance prerequisites and sentinel were
removed and their absence verified. Existing network configuration was unchanged.
Owned local image tags, probe containers and build scratch were removed.

Local validation passed 190 lab tests, Ruff, ShellCheck, Ansible syntax checks,
distribution tests and documentation link contracts. No shared product or Kind
behavior changed, so Kind was not rerun for this increment. This evidence covers
basic installation and its teardown on that revision/target; it does not establish
application conformance, general upgrade safety or production readiness. Detailed
records remain private under ignored `.local/` and are not committed.
