# Security policy

## Reporting a vulnerability

Please report security issues privately through
[GitHub Security Advisories](https://github.com/U4mAzot/saldeo-xero-bridge/security/advisories/new)
rather than in a public issue. You will get an answer within a few days.

## How the project handles sensitive data

- Secrets (Saldeo API token, Xero client secret, webhook URL) are read only from environment
  variables, never from the configuration file, and are masked in every log line.
- The Xero token file is written atomically with owner-only permissions (0600).
- XML from Saldeo is parsed with `defusedxml` (no external entities, no entity expansion).
- All endpoints use HTTPS with certificate verification.
- The Docker image runs as an unprivileged user; the compose file adds a read-only root
  filesystem, `no-new-privileges` and drops all capabilities.

## Automated checks

CodeQL, Bandit, pip-audit, gitleaks, Trivy and a security test suite run on every push and weekly.
