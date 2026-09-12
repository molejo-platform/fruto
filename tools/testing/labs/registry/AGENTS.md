# AWS registry lab

- Read README.md before changing this tool. Keep AWS selection in explicit inputs.
- Preserve existing VPC/subnet/routes/IAM/bucket resources. Only EC2/root EBS/SG
  belong to OpenTofu; parameter lifecycle belongs to the journal/SDK helper.
- Never move credentials into Terraform, environment dumps, command arguments,
  Ansible transport payloads or reports. Guest-side credential code must redact
  errors and use stdin when invoking htpasswd.
- Ownership intent precedes effects. Preserve state on cleanup failure. Do not
  turn AWS observation errors into successful absence, or reuse run directories.
- Unit tests are local. A live AWS cycle creates billable resources, pushes an
  image and removes resources; execute only with user authorization.
- Keep code specific to this registry lifecycle. Do not introduce cloud-neutral
  provisioner interfaces or change Molejo product conformance profiles here.
