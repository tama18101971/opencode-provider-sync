# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-16

First release of the improved fork of
[opencode-openrouter-providers](https://github.com/Arnaud-Mat/opencode-openrouter-providers).

### Added

- OpenCode 2.2.6+ v2 configuration support: writes `providers.openrouter.models.<model>.variants`
  array entries with `body.provider` routing options (pinning via `only` + `allow_fallbacks`,
  optional `Provider: Auto (OpenRouter)` sort-by-price variant).
- Safe JSONC handling with a custom span-preserving parser: comments, trailing commas, UTF-8 BOM /
  UTF-16 encodings, CRLF/LF, indentation, key order and unknown fields are preserved.
- Variant ownership tracking in a separate per-target state file with exact snapshots; user
  variants and user-modified variants are never overwritten; conflicts are reported.
- Managed variant id prefix `Provider: ` to keep built-in reasoning variants intact.
- Model selection modes: configured models by default, explicit `--model`, `--free-only`,
  tool settings model list, exclusions, provider exclusions, optional `--add-missing`.
- Provider filters: name/tag allow/deny lists, input/output max price, tools, reasoning, context,
  required parameters, quantization, endpoint availability (`include_unavailable`).
- Provider sorting: name, input price, output price, estimated request cost (default 10 000 input
  / 2 000 output tokens) and user priority.
- OpenRouter client restricted to official HTTPS endpoints: TLS verification, timeouts, size
  limits, redirect validation, retries with exponential backoff/jitter, HTTP 429/5xx/408
  handling, `Retry-After`; no API key required or sent.
- Local API cache with configurable TTL (default 6 hours), atomic writes and protection against
  using stale cache for removals without explicit permission.
- Empty/partial/malformed API responses never remove existing variants; only HTTP 404 removes
  tool-owned variants for a model.
- Transactional updates: inter-process file lock, compare-before-write conflict detection,
  timestamped backups (default keep 10) with SHA-256 manifests and ownership state snapshots,
  temp file + fsync + atomic replace with Windows retries, post-write verification and rollback.
- Backup commands: create/list (`backup`, `backup --list`), restore (`restore NAME`,
  `restore --latest`, `restore --list`, `--dry-run`, integrity checks, safety backup, redacted
  diff).
- CLI: `discover`, `list-models`, `list-providers`, `update`, `status`, `validate`, `backup`,
  `restore`, `install-schedule`, `uninstall-schedule`; options `--config`, `--model`, `--free-only`,
  `--exclude-model`, `--exclude-provider`, `--dry-run`, `--diff`, `--sort`, `--verbose`,
  `--quiet`, `--yes`, `--offline`, `--no-cache`, `--help`, `--version` and additional safety
  flags.
- Tool settings in TOML (`examples/config.toml`) with validation; `tomli` backport only on
  Python 3.10 (stdlib `tomllib` on 3.11+).
- Windows integration: `scripts/install.ps1`, `scripts/uninstall.ps1`, optional Task Scheduler
  task (daily 08:00 local by default), no admin rights, no execution policy changes.
- Linux/macOS support: `scripts/install.sh`, `scripts/uninstall.sh`, cron and launchd schedule
  management.
- Secret redaction in logs and diffs.
- Documentation in English and Russian, upstream audit (`docs/UPSTREAM_AUDIT.md`), security policy,
  examples before/after, GitHub Actions CI for Windows/Linux/macOS and Python 3.10–3.13.

### Fixed (compared to upstream)

- Upstream wrote deprecated `provider.*` variants that OpenCode 2.2.6 ignores when
  `providers.openrouter.models` exists; replaced with current v2 format.
- Upstream overwrote user/reasoning variants; now ownership-aware and non-destructive.
- Upstream's regex-based JSONC stripping could corrupt strings containing `,}` or `,]`; replaced
  with a proper parser.
- Upstream rewrote the whole file and lost comments/formatting/BOM/CRLF; now surgical edits only.
- Upstream fetched and added all models; now configured models only by default.
- Upstream had no locking, atomic write, verified backups, cache, retries/backoff or input
  validation; added all of the above.

### Known limitations

- Estimated request cost ignores prompt caching, reasoning tokens, long-context price overrides
  and other conditional tariffs.
- Data-retention/ZDR policy is not exposed per endpoint by the public OpenRouter endpoints API,
  so no such filter is offered.
- Models that advertise no endpoints (routers, `:batch`, some aliases) are skipped with a warning;
  existing variants are kept.
- Backups are unencrypted byte copies; protect the per-user data directory.
