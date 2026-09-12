# Disposable K3s integration

- Read README.md and ../registry/AGENTS.md.
- Keep infrastructure here; product journeys belong to tools/internal/conformance.
- Registry precedes K3s; reverse destruction order and ownership must survive
  partial failure and interrupted state writes. Never overwrite run directories.
- Never expose API/SSH publicly or transport secrets through Ansible S3, state,
  command arguments, logs, fixture images or reports. Never disable TLS checks.
- Registry credentials are rendered on the node by its IAM role; do not export
  kubeconfigs. Reads that fail cannot establish readiness or resource absence.
- Unit tests do not prove AWS acceptance. Only run live cycles with authorization
  and confirm all created resources are removed, including test-only prerequisites.
