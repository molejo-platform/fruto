# Disposable infrastructure labs

These instructions extend ../../AGENTS.md.

- Molejo owns its development/test stacks here, including OpenTofu and Ansible.
  Never depend on a sibling Foundation checkout or move product test infrastructure there.
- Registry/K3s helpers assemble infrastructure and prove their integration.
  Product journeys remain in tools/internal/conformance; do not duplicate them here.
- Keep pure decisions in model.py and effects in the concrete cloud helpers.
- Read each lab README.md and AGENTS.md before changing its lifecycle.
- Keep credentials, state, inventories and execution journals in private ignored .local/.
- Run just lab-check and just script-check. Cloud acceptance requires explicit
  authorization and verified teardown, including any temporary prerequisites.
