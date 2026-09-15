# Testing concepts, naming proposal, and inventory

Inventory reviewed against repository sources on 2026-09-14. This document
describes the testing tools, not the Molejo product architecture. It proposes
vocabulary for the next environment/suite composition without renaming existing
commands, changing report schemas, or declaring new features implemented.

The [operational guide](README.md) owns commands and mutation boundaries. The
[conformance runner guide](../cmd/molejo-conformance/README.md) owns compiled
profile operation. Component-level unit and integration test commands remain in
the [contributing guide](../../docs/en/CONTRIBUTING.md).

## Vocabulary from macro to micro

Recommended names are proposals for agreement. Existing code identifiers retain
their current meaning.

| Concept | Recommended name (EN / PT-BR) | Meaning | Naming alternatives and tradeoffs |
| --- | --- | --- | --- |
| Whole toolset | Molejo Test Tools / Ferramentas de Teste da Molejo | The collection of environment preparation, suite execution, evidence, and cleanup tools. Not a new executable. | Molejo Testing is shorter. Molejo Test Framework suggests more infrastructure and extension machinery than currently needed. |
| Environment assembly definition | Environment composition / Composição de ambiente | A concrete recipe selecting components, strategies, prerequisites, and lifecycle order. | Environment recipe / Receita de ambiente is approachable. Avoid profile and scenario here: both already mean something in the runner. |
| Prepared resources | Test environment / Ambiente de testes | An identified set of resources and references available for testing or investigation. It can outlive one suite execution. | Lab / Laboratório is useful for a concrete disposable implementation, but does not describe every existing target. |
| Resource under examination | Test target / Alvo de teste | The subset a particular test addresses: a CP endpoint, cluster, registry, or installation. | Target is already used by the conformance runner. It is not the entire environment. |
| Related verification purpose | Test suite / Suíte de testes | A named group of checks or journeys that proves a bounded property, such as installation or application lifecycle. | Verification suite emphasizes acceptance; use suite as the default. Not every current harness is already a separately selectable suite. |
| Versioned product guarantee | Conformance profile / Perfil de conformidade | A compiled, versioned contract executed by the conformance runner, such as alpha-core/v1. | Treat this as the existing way to express a product-conformance suite contract, not a mandatory extra layer for every infrastructure check. |
| Concrete case or journey | Scenario / Cenário | A case within a profile, with required status, a timeout, and execution logic. | Journey / Jornada is a useful description for a multi-step product scenario. Preserve Scenario in existing code. |
| Observed condition | Check / Verificação | A bounded observation and judgment, such as image digest equality or successful pairing. | Assertion / Asserção is the existing recorded result within a conformance scenario. Not every infrastructure check produces that schema. |
| Execution engine | Runner / Executor | Executes a profile or checks and records their outcomes. | Keep molejo-conformance as the current product runner name. Do not use it as the name for all infrastructure tooling. |
| Effect coordination | Harness / Orquestrador de testes | Prepares dependencies, invokes commands, collects diagnostics, and coordinates lifecycle effects. | Coordinator / Coordenador is clearer in explanatory prose. It does not own product assertions. |
| One invocation with results | Test run / Execução de testes | A particular suite/profile execution against an identified target, with inputs and evidence. | Run is concise in implementation. Distinguish its identity from a reusable environment's identity in the proposed composition. |

These concepts form two related branches, not a single inheritance hierarchy:

```text
Molejo Test Tools
  Environment composition -> test environment -> concrete targets
  Test suite -> scenario -> checks
       |
       +-- product conformance uses the existing versioned profile contract

A test run executes a suite against targets in an environment.
The harness coordinates resources; the runner judges the selected contract.
```

Do not call the macro toolset Testkit: that name is already used in the project
for the application/fixture exercised by tests. A capability is a product
function; a capability suite verifies that function. A suite is not itself a
capability exposed by the CP.

## Environment lifecycle and suite lifecycle

An environment answers **where and with which resources**. A suite answers
**which property must be demonstrated**. A composition connects the two without
making suite assertions choose infrastructure implementations.

For the proposed reusable environment workflow:

1. Select a concrete composition and declare account, region, network, artifact
   locations, and external references.
2. Read prerequisites and validate the requested combination before provisioning.
3. Set up resources in dependency order and record their identities and ownership.
4. Execute one or more suites, or investigate manually, against that environment.
5. Clean up each suite's temporary fixtures while keeping the environment usable.
6. Tear down the environment's owned resources and verify removal, preserving
   supplied resources and retained evidence.

The same environment may serve several test runs. A later requested suite must
validate its requirements against the available environment. Unsupported or
missing requirements must be explicit; do not silently provision a different
topology or claim coverage from skipped checks.

Setup prepares the resources required at a suite's entry point. An installation
suite needs an installation target; an application suite needs Molejo already
installed. Therefore setup must not always install the product unconditionally.
A composition can order installation, application, and uninstallation suites
without hiding their prerequisites or effects.

An **uninstallation suite** verifies a Molejo removal contract, including what
must remain. **Environment teardown** removes lab infrastructure and controls
cost. Neither operation proves the other. Application withdrawal is a third,
narrower operation and is not product uninstallation.

Current Kind and EC2/K3s compositions combine preparation and cleanup within
their lifecycle commands. A common reusable environment API is proposed, not
available merely because this document uses setup and teardown as concepts.
Existing cleanup ledgers and target verification remain authoritative.

## Configuration and composition boundaries

| Part | Responsibility |
| --- | --- |
| Shared prerequisites | Operator-prepared resources such as a VPC, hosted zone, and ACM certificate. Pass references; do not depend on a sibling Foundation checkout. |
| Declarative inputs | State the requested composition and concrete strategy choices. A discriminator such as registry.type=ecr groups the fields for that choice. Only implement choices used by a real composition. |
| Resolved plan | Record validated choices, dependencies, and intended effects. Explicit rules replace automatic provider fallbacks. |
| Execution state | Record attempted operations and actual resource identities, ownership, outputs, and cleanup results. Teardown uses this record and verifies the target rather than reconstructing ownership from edited inputs. |
| Suite requirements | Declare the dependencies and permitted effects needed by that suite. This does not require a general capability-discovery engine. |
| Resolved dependencies | Supply each consumer only what it needs: a registry repository map for a publisher, immutable image references for installation, or a CP endpoint and authorized identity for a product runner. |

Functional core, imperative shell means pure validation and decisions operating
on input data, including observations supplied by the shell. AWS queries,
OpenTofu, Ansible, builds, publication, and journal writes remain effects.
Start with explicit functions and ordering for one composition; a generic DAG
engine, plugin registry, base-class hierarchy, and automatic strategy discovery
are not requirements.

## Current inventory

Available means an implementation and entry point were inspected in the
repository. It does not mean every possible target combination was accepted,
or that cloud resources are currently running. Follow the linked operational
documents for prerequisites and recorded acceptance conditions.

| Available item | Classification | Scope and limits | Source / entry point |
| --- | --- | --- | --- |
| Conformance runner | Product runner | Lists, plans, runs, and cleans up compiled profiles against an explicit CP target. It does not provision infrastructure. | [molejo-conformance](../cmd/molejo-conformance/README.md) |
| alpha-core/v1 | Versioned product profile | Authentication, deployment of an immutable stateless application, readiness, current observability, withdrawal, tombstone behavior, and cleanup. Not a universal stateless workload guarantee. | [Profile catalog](../internal/conformance/catalog.go), [runner guide](../cmd/molejo-conformance/README.md) |
| http-publication/v1 | Versioned product profile | Exact and SubdomainPool publication, real TLS verification, address removal, withdrawal, and cleanup. External public DNS and edge acceptance remain separate. | [Profile catalog](../internal/conformance/catalog.go), [runner guide](../cmd/molejo-conformance/README.md) |
| Disposable Kind journey | Environment and execution composition | Local Registry and Kind, image preparation, repeated installation, both compiled profiles, and teardown. | [Kind operation and evidence](README.md#disposable-kind-evidence), [kind-conformance.sh](kind-conformance.sh) |
| EC2 Registry lab | Infrastructure lab | Registry provisioning, TLS/authentication, image push/pull, and owned cleanup. | [Registry lab](labs/registry/README.md), [registry-lab.sh](registry-lab.sh) |
| EC2/K3s lab | Infrastructure composition | Registry plus K3s, runnable workload checks, restart checks, and cleanup. Infrastructure readiness is not Molejo application conformance. | [K3s lab](labs/k3s/README.md), [k3s-lab.sh](k3s-lab.sh) |
| Basic Molejo EC2/K3s installation | Installation composition | Clean revision build, existing Registry/K3s lab, native installation, private installation evidence, and cleanup recovery. No compiled application profiles. | [Installation lab](labs/k3s_install/README.md), [molejo-k3s-install.sh](molejo-k3s-install.sh) |
| Existing-target prerequisites | Checks and bounded smokes | installation, metrics-current, storage-rwo, publication-binding, and registry-private. Different mutation boundaries; metrics-current is not CloudWatch history or performance qualification. | [Harness matrix](README.md#harness-matrix), [molejo-conformance.sh](molejo-conformance.sh) |
| Existing-context CP lifecycle | Installation lifecycle harness | verify, install, teardown, and cycle against an explicit Kubernetes context. Not a standalone versioned uninstallation suite. | [Persistent K3s checks](README.md#persistent-k3s-checks), [control-plane-k3s.sh](control-plane-k3s.sh) |
| TLS configuration verification | Existing-target check | Verifies the supplied TLS setup configuration; does not provision a public CA or DNS. | [tls-k3s.sh](tls-k3s.sh), [operational guide](README.md#persistent-k3s-checks) |
| Public edge acceptance | External network checks | Read-only HTTPS probes and private evidence; does not install or mutate infrastructure. | [Public edge acceptance](README.md#public-edge-acceptance), [public-edge-acceptance.sh](public-edge-acceptance.sh) |
| Offline lab tests | Implementation regression tests | pytest/Ruff and related validation of infrastructure helpers. They do not establish live AWS acceptance. | [Lab development](labs/README.md#local-development) |

## Proposed suite names

The identifiers below are discussion candidates, not CLI options or registered
profiles. Do not rename alpha-core/v1 or http-publication/v1 as part of adopting
this vocabulary.

| Purpose | Recommended label / candidate ID | Alternatives | Current status |
| --- | --- | --- | --- |
| Install Molejo and prove readiness/repetition | Installation suite / installation | platform-installation, install | Existing harness coverage; an independent reusable suite is proposed. |
| Remove Molejo and verify declared preservation | Uninstallation suite / uninstallation | platform-removal, uninstall | Existing lifecycle operations; a dedicated preservation contract is not established by those operations alone. |
| Exercise a bounded stateless application lifecycle | Stateless application suite / application-stateless | stateless-lifecycle, application-lifecycle | alpha-core/v1 supplies related coverage today; a renamed or broader suite is not implemented. |
| Verify HTTP publication | HTTP publication suite / publication-http | http-publication | Existing contract is http-publication/v1; retain that identifier. |
| Verify a specific product capability | Capability suite / capability-<name> | feature-<name> | A naming family, not a generic implemented suite. Specify the property and prerequisites. |
| Verify CloudWatch logs or metrics integration | CloudWatch capability suite / capability-cloudwatch | observability-cloudwatch | Proposed. Distinguish log and metric requirements and results; existing current-metrics checks do not prove it. |
| Measure load, limits, and saturation | Capacity suite / capacity | performance, load | Proposed and separate from capability verification. Requires a workload model and acceptance thresholds. |

In PT-BR, use **capability / funcionalidade** for a product function such as
CloudWatch integration, and **capacidade / desempenho** for load and limits.
"Suíte de capacidade" alone otherwise risks describing two different purposes.

Name suites by the property tested. Put the provider/topology in the environment
composition name unless the provider is itself part of the guarantee, as with
CloudWatch. A stateless application suite can target multiple environments only
after its prerequisites and each supported combination are verified.

## Implemented environment composition

The selected name is **aws-fargate-k3s**. The earlier alternative `m01-aws`
communicated the roadmap milestone but was less descriptive outside planning.

The implemented path uses environment-owned ECR repositories, CP/Console on Fargate,
minimal Single-AZ RDS, and EC2/K3s; it consumes existing Route 53 and certificate
references. Charts may remain local artifacts. Backups, final snapshots,
Multi-AZ, EKS, and other strategies are outside this initial disposable scenario
unless explicitly selected for a later experiment.

The concrete local runner now covers the complete M1-M9 path: ECR delivery, RDS,
CP/Console on Fargate, EC2/K3s, private Agent runtime, and the two compiled
conformance profiles. The application stage reuses the Control Plane ALB and owns
only its host-based rule, target group, security-group rules, DNS aliases, and
Testkit repository. Its current `stateless_application` verification coordinates
one acceptance run as part of this concrete composition; it is not a reusable
multi-suite API. Separating suite execution from environment setup remains a later
decision that should not introduce a generic DAG or plugin registry prematurely.

## Evidence and acceptance vocabulary

- **Implemented:** a tool or contract exists in the repository.
- **Locally verified:** checks passed under recorded local conditions.
- **Accepted on a target:** a recorded run passed for a revision, topology, and
  declared prerequisites. This does not qualify other combinations.
- **Suite outcome:** whether its requested properties passed, failed, or could
  not be evaluated; skipped coverage is not a demonstrated property.
- **Cleanup outcome:** whether the run's owned resources were removed or a
  deliberately retained environment remains open. Retention is not teardown.
- **Cycle acceptance:** requested verification passed and final teardown was
  confirmed for a cycle that requires destruction.

For the existing conformance runner, report.json is the authoritative verdict
and JUnit is a projection. Environment lifecycle and installation records retain
their own meanings; no universal report schema is introduced here. Keep private
state and credentials under ignored .local/ and publish only sanitized evidence.

## Naming decisions still open

Agree on the macro label, environment-composition label, and suite display names
before exposing a new shared CLI. Preserve current command names, profile IDs,
scenario IDs, and report fields until a separate implementation explicitly
requires changes. This glossary is documentation and a decision aid, not a
requirement to create a code abstraction for every row.
