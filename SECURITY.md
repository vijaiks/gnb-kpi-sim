# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub:
[Report a vulnerability](https://github.com/vijaiks/gnb-kpi-sim/security/advisories/new)
(Security tab → "Report a vulnerability"). Do not open a public issue for a security problem.

Include the version or commit, what you ran, and what an attacker could do. You should get a
first answer within 14 days. This is a one-person project, so a fix may take longer; the
advisory will say when it is fixed.

## Supported versions

Only the latest release gets security fixes.

## Scope and deployment model

gnb-kpi-sim is a local development and research platform, not a production system:

- It is meant for a local kind or k3s cluster. Every service is cluster-internal and is
  reached through `kubectl port-forward` on localhost.
- The simulator control API has **no authentication**. Do not expose it, ClickHouse, Kafka,
  Redis or Grafana to a network you do not control.
- Passwords are generated in the cluster by `deploy/scripts/ensure-secrets.sh` and never
  stored in the repo. If you find a secret in the repo or its history, report it as above.
- The data is synthetic; no real network or subscriber data is involved.

Problems that need one of these components to be exposed on purpose are hardening requests:
open a normal issue for them.
