# Security Policy

## Supported versions

| Version | Supported |
| --- | --- |
| 0.1.x | Yes |

## Security model

`opencode-provider-sync` edits user configuration that may contain API keys and other secrets.
Security is therefore treated as a primary requirement.

### Network

- Only two official public endpoints are ever contacted, over HTTPS only:
  - `https://openrouter.ai/api/v1/models`
  - `https://openrouter.ai/api/v1/models/{author}/{slug}/endpoints`
- Host, scheme, port and credentials in redirects are validated; redirects to any other host are
  refused.
- TLS certificates and hostnames are verified with Python's default SSL context (system trust
  store).
- Every request has a configurable timeout, a response size limit and a Content-Type check.
- HTTP 429, 408, 5xx and transport errors are retried with exponential backoff, jitter and
  optional `Retry-After` support (bounded).
- **No API key is read, stored or sent.** The tool does not read `OPENROUTER_API_KEY` or any
  OpenCode credentials. If you use a proxy configured through standard system proxy environment
  variables, requests go through that proxy.
- The tool never sends configuration contents or any user data to OpenRouter or any third party.
  Model IDs are the only user-derived values placed in URL paths, and they are strictly validated
  and percent-encoded.
- Offline mode (`--offline`) performs no network requests at all.

### Untrusted API data

- All OpenRouter responses are treated as untrusted input: strict type/schema validation, bounded
  array lengths and sizes, no `eval`/`exec`, no dynamic code execution.
- Empty, partial, malformed or mismatched responses never delete existing variants. An empty
  endpoints list is reported and skipped; HTTP 404 is the only authoritative signal used for
  removing tool-owned variants of a missing model.
- Stale cache is never used to remove variants unless explicitly allowed
  (`cache.allow_stale_updates = true` or `--allow-stale-cache`). `--offline` without that
  permission skips stale updates and keeps existing variants.

### Configuration safety

- Only `providers.openrouter.models.<model>.variants` entries created by this tool are modified.
  Ownership is tracked outside OpenCode configuration in a separate state file with exact
  snapshots. Unknown, unreadable or missing ownership data means "user-owned".
- User variants, reasoning settings, third-party providers, MCP servers, agents, plugins, API keys,
  `disabled_providers`, `enabled_providers`, UI settings and unknown fields are preserved.
- Managed variant ids start with `Provider: ` to avoid colliding with built-in reasoning variant
  ids (`low`, `high`, `max`, ...). Name conflicts with user variants are never overwritten.
- Writes are transactional: inter-process lock, compare-before-write conflict detection, timestamped
  backup with SHA-256 manifest and ownership snapshot, temp file in the same directory, `fsync`,
  atomic `os.replace` with Windows retries, post-write verification and rollback if state saving
  fails.
- `--dry-run` writes nothing: no configuration, backups, ownership state, cache or log file.
- Secret redaction is applied to log records and unified diffs. Diff lines conservatively hide
  values of non-allowlisted keys and secret-looking token patterns (`sk-...`, `sk-or-v1-...`,
  `Bearer ...`). Logs and error messages never include API keys from OpenCode configuration.

### Backups and state may contain secrets

- Backups are byte-for-byte copies of configuration files and can contain API keys.
- On Windows they live under `%LOCALAPPDATA%\opencode-provider-sync\backups` (per-user local
  profile); on POSIX under `$XDG_STATE_HOME/opencode-provider-sync/backups` with `0700` directory
  and `0600` files.
- Do not copy backups to Git, public folders or cloud sync services. The project `.gitignore`
  excludes local configs, backups, cache, state, logs and secrets.
- `uninstall.ps1` / `uninstall.sh` keep tool data and backups by default; removing them requires
  explicit consent/flag.

### Privileges and background activity

- No administrator/root rights are required.
- The installer does not change PowerShell execution policy and does not modify OpenCode
  configuration or run an update automatically.
- Scheduled updates are optional and installed only with explicit consent
  (`install-schedule`, `install.ps1 -WithSchedule`, `install.sh --with-schedule`).
- Scheduled runs use `update --yes --quiet` and keep all validation, locking, backup and conflict
  checks.

## Reporting a vulnerability

Please report security issues privately to the repository maintainers (do not publish exploit
details or real configuration files/secrets in public issues). Include:

- affected version and platform;
- reproduction steps using synthetic configuration and no real secrets;
- expected vs actual behaviour;
- impact assessment.

## Out of scope / known limitations

- The tool cannot prevent another process from modifying a file in the tiny window between the
  final conflict check and the atomic replace; it re-checks immediately before replacement and
  uses an advisory lock for its own instances.
- OpenCode configuration may contain `{env:...}` references; the tool preserves them but cannot
  protect environment variables or external secret files themselves.
- Backups are not encrypted at rest; rely on OS user profile permissions and disk encryption.
- Endpoint data (prices, availability, quantization, etc.) is public API data and may change;
  no "fastest" or "most reliable" claims are made.
