# GitHub repository settings

The settings this repository expects. Files in the repo (`.github/`) cover Dependabot, the
issue and PR templates and CI; the items below are set in the GitHub UI or API.

## Branch protection on `main` (set first, right after the repo goes public)

Settings → Rules → Rulesets (or Branches → Branch protection rule), target `main`:

- [ ] Require a pull request before merging (0 approvals needed: one maintainer)
- [ ] Require status checks to pass, branch up to date before merging. Required checks:
      `lint`, `test (3.11)`, `test (3.12)`, `golden`, `integration`, `schema-compat`,
      `docker`, `secrets`, `links`
- [ ] Require linear history: off (merge commits are used)
- [ ] Block force pushes
- [ ] Block deletion of `main`
- [ ] Include administrators

## General

- [ ] Description: "Synthetic 5G NR gNB performance data (3GPP TS 28.552 counters, TS 28.554
      KPIs) for rApps and forecasting: simulator, Kafka, ClickHouse, Grafana on Kubernetes"
- [ ] Topics: `5g`, `ran`, `3gpp`, `o-ran`, `kafka`, `clickhouse`, `kubernetes`, `rapp`,
      `simulator`
- [ ] Features: Issues on; Wiki off; Projects off; Discussions off (for now)
- [ ] Pull requests: allow merge commits; automatically delete head branches

## Security (Settings → Code security)

- [ ] Private vulnerability reporting: on (SECURITY.md points to it)
- [ ] Dependabot alerts and Dependabot security updates: on
- [ ] Secret scanning and push protection: on
- [ ] Code scanning (CodeQL default setup): optional

## Actions (Settings → Actions → General)

- [ ] Workflow permissions: read repository contents only (`ci.yml` also sets
      `permissions: contents: read`)
- [ ] Do not allow Actions to create or approve pull requests
- [ ] Fork pull request workflows: require approval for first-time contributors

## Releases

- Tags `vX.Y.Z` are annotated and made on `main`; the GitHub release notes come from the
  matching `CHANGELOG.md` section.
- Before tagging, set the release date in `CHANGELOG.md` and `date-released` in
  `CITATION.cff`, and check that `pyproject.toml`, `sim/__init__.py` and
  `deploy/helm/sim/Chart.yaml` (`appVersion`) have the version.
