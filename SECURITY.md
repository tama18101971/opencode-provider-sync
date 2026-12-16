# Security Policy

## Supported versions

| Version | Supported |
| --- | --- |
| 0.2.x | Yes |
| 0.1.x | Security fixes only |

## Security model

`opencode-provider-sync` edits user configuration that may contain API keys and other secrets.
Security is therefore treated as a primary requirement.

### Network

- Only two official public endpoints are ever contacted, over HTTPS only:
  - `https://openrouter.ai/api/v1/models` (also provides optional reasoning capability metadata)
  - `https://openrouter.ai/api/v1/models/{author}/{slug}/endpoints`
- Reasoning effort/provider selections are written to OpenCode configuration using the captured
  verified `settings.reasoning` + `body.provider` structure; the tool itself still never performs
  inference requests or sends configuration data anywhere.
- Host, scheme, port and credentials in redirects are validated; redirects to any other host are
  refused.
- TLS certificates and hostnames are verified with Python's default SSL context (system trust
  store).
- Every request has a configurable timeout, a response size limit and a Content-Type check.
- HTTP 429, 408, 5xx and transport errors are retried with exponential backoff, jitter and
  optional `Retry-After` support (bounded).
- **No API key is read, stored or sent.** The tool does not read `OPENROUTER_API_KEY` or any
  OpenCode credentials. If you use a proxy configured through standard system proxy environment
  variables, requests go through that proxy. The tool only retrieves public metadata;
  authentication and authorization of model inference requests remain the responsibility of
  OpenCode.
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
  `Bearer ...`). Structural variant keys (`effort`, `require_parameters`) are allow-listed so the
  diff can show the requested reasoning effort; arbitrary keys/values remain redacted. Logs and
  error messages never include API keys from OpenCode configuration.
- Scheduled update runs append a redacted summary to
  `<log directory>/scheduled-update.log` (user data/log directory; see `status`). The summary
  contains timestamps, version, result, exit code, duration, counters, cache usage, target path,
  warnings and errors; it never includes configuration contents, API keys, tokens, passwords or
  authorization headers. The log is rotated (default 1 MiB, 3 archives; configurable under
  `[logging]`), so it cannot grow without bound. `--quiet` still writes this persistent log;
  `--dry-run` does not. The log writer is best-effort and never breaks an update.
- Per-model overrides and limits are validated before use; unknown/invalid types and constraint
  conflicts never cause ambiguous configuration edits (existing variants/state are preserved).

### Backups and state may contain secrets

- Backups are byte-for-byte copies of configuration files, are not encrypted, and can contain
  sensitive data including API keys.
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
- Windows Task Scheduler integration uses static Windows PowerShell 5.1 scripts passed with
  `-EncodedCommand`; user-controlled values (task name, time, executable, arguments) are passed
  through environment variables and are never interpolated into script text or a shell command
  line. The task runs as the current user with Interactive logon and LeastPrivilege, stores no
  password and needs no administrator rights. It has `StartWhenAvailable=true`, `WakeToRun=false`,
  allows start/finish on battery, limits execution to 15 minutes, uses `IgnoreNew` concurrency and
  retries failed runs at most 3 times with a 5-minute interval. Status and deletion use structured
  PowerShell results and error categories/HRESULTs, not localized console text.

## Reporting a vulnerability

Please report security issues privately to the repository maintainers (for example via GitHub's
private vulnerability reporting on the repository Security tab when available, or by contacting
the maintainer privately). Do not publish exploit details or real configuration files/secrets in
public issues. Include:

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
- Endpoint data (prices, availability, quantization, etc.) and reasoning capability metadata are
  public API data and may change; no "fastest" or "most reliable" claims are made.
- Reasoning variants generated from `unsupported_policy = "include_unknown"` may be rejected or
  ignored by a provider if OpenRouter capability metadata is incomplete; the default policy is
  conservative (`skip`). Auto variants are subject to OpenRouter-side routing and
  `require_parameters`.
