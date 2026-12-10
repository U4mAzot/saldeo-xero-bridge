# Changelog

All notable changes are documented here, following [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and [Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-10

### Added
- Sync of cost invoices, sales invoices and corrections from SaldeoSMART to Xero
  (bills, sales invoices, credit notes) with the original file attached.
- Polish VAT rate mapping, NBP exchange rates with business-day lookback, contact matching.
- Failover: retries with backoff, rate limiting, circuit breakers, run lock, SQLite state,
  dead-letter retries, duplicate protection, atomic token rotation.
- CLI (`sync`, `check`, `auth`, `status`, `retry`), dry-run, JSON report, webhook notifications.
- Docker image, n8n workflow template, CI and security workflows.
