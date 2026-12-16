# opencode-provider-sync

Safe manager of **OpenRouter provider-choice variants** for **OpenCode 2.2.6+**.

It discovers which upstream providers (endpoints) serve your configured OpenRouter models and
maintains one OpenCode variant per provider, so you can choose a specific provider (or
`Auto (OpenRouter)`) directly from OpenCode's model variant selector.

This is an improved, independent fork of
[Arnaud-Mat/opencode-openrouter-providers](https://github.com/Arnaud-Mat/opencode-openrouter-providers)
(MIT). It targets the current OpenCode v2 configuration format and prioritises configuration
safety, security and predictable behaviour on Windows 11 (with Linux/macOS support).

> Русская версия: [README.ru.md](README.ru.md)

## Why a fork?

The original tool can be useful, but it has correctness and safety problems on modern OpenCode:

| Area | Original project | This fork |
| --- | --- | --- |
| Config format | Deprecated `provider.openrouter.models...variants` object | Current `providers.openrouter.models.<model>.variants` array with `body.provider` |
| OpenCode 2.2.6 | Ignored when `providers.openrouter.models` already exists | Verified against OpenCode 2.2.6 (see `docs/UPSTREAM_AUDIT.md`) |
| User variants | Overwritten for every generated model | Never overwritten; ownership is tracked separately; conflicts are skipped with a warning |
| Reasoning variants | Could be lost | Preserved; managed ids start with `Provider: ` and cannot collide with built-in effort ids |
| JSONC | Regex-based stripping that can corrupt strings; rewrites the whole file | Span-preserving JSONC parser; only the target variants array is edited; comments, formatting, BOM, CRLF/LF, indentation and unknown fields are preserved |
| Model scope | Fetches and adds the entire catalog | Only already configured OpenRouter models by default |
| API failures | Returned as empty results; no retry/backoff/validation | Strict validation; empty/malformed/partial responses never remove variants; retries with exponential backoff for 429/5xx/timeouts |
| Cache / offline | None | Local cache (6 h default), TTL, offline mode, stale-cache protection |
| Writes | Direct overwrite, single `.bak` | Lock, compare-before-write, timestamped verified backups (keep 10), temp file + fsync + atomic replace with Windows retries, rollback |
| Install | cron/launchd installed and update runs without asking | Optional schedule with explicit consent; Windows Task Scheduler + cron + launchd; no admin rights |
| Secrets | Could appear in naive output | Redacted in logs and diffs; no API keys are read or sent |

Detailed audit: [docs/UPSTREAM_AUDIT.md](docs/UPSTREAM_AUDIT.md).

## Requirements

- **OpenCode Desktop or CLI 2.2.6 or newer** (v2 configuration with `providers.*`).
- **Python 3.10+** (tested on 3.12 locally; CI covers 3.10–3.13).
- **OpenRouter public API** reachable over HTTPS. No OpenRouter API key is required or used.
- **Windows 11 x64** is the primary target; Linux and macOS are supported.
- No administrator/root rights are required.

Runtime dependencies: **none** on Python 3.11+; on Python 3.10 the `tomli` backport is installed
because the standard library has no `tomllib` before 3.11.

## Installation

### Windows 11 (PowerShell, no admin)

From the repository root:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1
```

`-ExecutionPolicy Bypass` applies only to this process; the script never changes the system
execution policy. If your policy already allows local scripts, `.\scripts\install.ps1` works too.

The installer:

1. Finds Python 3.10+ (`py -3`, `python`, `python3`, or `-PythonPath <path>`).
2. Creates a private virtual environment in `%LOCALAPPDATA%\opencode-provider-sync\venv`.
3. Installs this package into it and creates `%LOCALAPPDATA%\opencode-provider-sync\bin\opencode-provider-sync.cmd`.
4. Adds that `bin` directory to your **user** `PATH` (no admin rights).
5. Optionally asks whether to install the daily scheduled update (default **No**). Use
   `-WithSchedule` to install it without a prompt, `-NoSchedule` to skip the question, and
   `-ScheduleTime HH:MM` (default `08:00`) to choose the local time.

The installer **does not** modify OpenCode configuration, does **not** run an update, and does
**not** change the execution policy. After installation, open a new terminal and continue with
[Quick start](#quick-start).

Uninstall:

```powershell
.\scripts\uninstall.ps1
# keeps tool data/backups; asks separately before removing data
.\scripts\uninstall.ps1 -RemoveData
```

### Linux / macOS

```bash
./scripts/install.sh
# optional explicit consent to install the daily schedule:
./scripts/install.sh --with-schedule --schedule-time 08:00
```

The script creates a venv under `${XDG_DATA_HOME:-~/.local/share}/opencode-provider-sync`, a
wrapper in `~/.local/bin/opencode-provider-sync` (override with
`OPENCODE_PROVIDER_SYNC_BIN_DIR`), and does not touch OpenCode configuration or run an update.

Uninstall with `./scripts/uninstall.sh` (keeps backups/data) or
`./scripts/uninstall.sh --purge-data` (explicitly deletes tool data).

### Manual / pip install (any OS)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    POSIX: source .venv/bin/activate
python -m pip install .
opencode-provider-sync --version
```

## Quick start

```powershell
# 1. See which OpenCode config files exist and which one would be used
opencode-provider-sync discover

# 2. Preview the plan and a redacted diff; nothing is written
opencode-provider-sync update --dry-run --diff

# 3. Apply (interactive confirmation is shown by default)
opencode-provider-sync update

# 4. Non-interactive / scheduled usage requires --yes
opencode-provider-sync update --yes
```

If several OpenCode config files are found, the tool refuses to choose silently. Pass
`--config "C:\path\to\opencode.jsonc"`, select interactively, set `config_path` in the tool TOML
settings, or rely on the saved target from a previous successful update.

### Commands

| Command | Purpose |
| --- | --- |
| `discover` | List discovered OpenCode configuration files, sources, precedence and target choice |
| `list-models` | List OpenRouter models (public API/cache); supports `--free-only`, `--exclude-model`, `--json` |
| `list-providers --model ID` | Show providers/endpoints, prices, quantization, estimated cost, tools/reasoning flags |
| `update` | Compute and apply provider variants for selected configured models |
| `status` | Show target, config validity, ownership state, backups, cache and schedule status |
| `validate` | Validate the target OpenCode configuration (JSONC + structural checks) |
| `backup [--list]` | Create a backup now (skips if current content already has an identical backup) or list backups |
| `restore [BACKUP] [--latest] [--list]` | Verify and restore a backup; supports `--dry-run`, `--diff`, `--yes` |
| `install-schedule` | Install optional daily scheduled update (needs `--yes` in non-interactive mode or confirmation) |
| `uninstall-schedule` | Remove scheduled update |

Common options: `--config PATH`, `--settings PATH`, `--sort {name,input,output,request_cost,priority}`,
`--exclude-provider PATTERN` (repeatable), `--dry-run`, `--diff`, `--offline`, `--no-cache`,
`--allow-stale-cache`, `--verbose`, `--quiet`, `--yes`, `--lock-timeout SECONDS`, `--help`,
`--version`.

Update/list-model options: `--model ID` (repeatable), `--free-only`, `--exclude-model PATTERN`
(repeatable), and for `update`: `--add-missing`.

### Examples

```powershell
opencode-provider-sync list-models --free-only
opencode-provider-sync list-providers --model "deepseek/deepseek-v4.1-flash-1214"
opencode-provider-sync list-providers --model "deepseek/deepseek-v4.1-flash-1214" --sort output --exclude-provider morph
opencode-provider-sync update --model "deepseek/deepseek-v4.1-flash-1214" --dry-run --diff
opencode-provider-sync update --free-only --yes
opencode-provider-sync backup --config "C:\Users\me\.config\opencode\opencode.jsonc" --list
opencode-provider-sync restore --latest --dry-run --diff
opencode-provider-sync validate
```

Model ids in examples are illustrative; check the current list with `list-models` or
`list-providers`.

## What is written to OpenCode

For each selected OpenRouter model the tool maintains entries in the **current** OpenCode v2
format:

```jsonc
"providers": {
  "openrouter": {
    "models": {
      "deepseek/deepseek-v3.2": {
        "variants": [
          // user variant: untouched
          { "id": "high", "settings": { "reasoningEffort": "high" } },
          // tool-owned variants (tracked in a separate state file):
          {
            "id": "Provider: Venice",
            "body": {
              "provider": { "only": ["venice/fp8"], "allow_fallbacks": false }
            }
          },
          {
            "id": "Provider: Auto (OpenRouter)",
            "body": { "provider": { "sort": "price" } }
          }
        ]
      }
    }
  }
}
```

- One variant per endpoint `tag` (not just per provider display name). If several endpoints share
  a display name, the tag is appended, e.g. `Provider: Fireworks (fireworks/turbo)`.
- `Provider: ` prefix avoids collisions with built-in reasoning variant ids (`low`, `high`,
  `max`, ...) and with user-defined variants in practice.
- `routing.allow_fallbacks = true` replaces `allow_fallbacks: false` with a soft pin.
- `routing.include_auto_variant = false` omits `Provider: Auto (OpenRouter)`.
- Only variants owned by the tool (recorded with an exact snapshot in the separate state file)
  are updated or removed. User variants and edited/unknown variants are treated as user-owned and
  never overwritten; a name conflict is reported and skipped.
- Comments, trailing commas, formatting, key order, BOM/encoding, line endings, third-party
  providers, MCP servers, agents, plugins, models, API keys, `disabled_providers`,
  `enabled_providers`, UI settings, reasoning settings and unknown fields are preserved.
- Repeated runs with unchanged API data are idempotent: no config write, no new backup, no state
  change.

Before/after example: [examples/opencode.before.jsonc](examples/opencode.before.jsonc) and
[examples/opencode.after.jsonc](examples/opencode.after.jsonc).

## Model selection

By default `update` processes **only OpenRouter models already configured in OpenCode**:
models under `providers.openrouter.models`, model selectors such as `"model": "openrouter/..."`,
agent/command model references, plus previously managed models in the state file. The whole
OpenRouter catalog is never added automatically.

- `--model ID` — update only the specified model(s). The model must be configured in OpenCode;
  pass `--add-missing` (or set `allow_new_models = true` in tool settings) to add an explicitly
  selected model that is not configured yet.
- `--free-only` — update only models whose public API pricing has `prompt == 0` and
  `completion == 0`. Models with unknown/variable pricing (e.g. `openrouter/auto`, value `-1`) are
  not considered free.
- `--exclude-model PATTERN` / `exclude_models` — exclude exact ids or glob patterns.
- `models = [...]` in tool settings — explicit managed model list. Models not configured in
  OpenCode are skipped with a warning unless `allow_new_models = true`.
- `--exclude-provider NAME_OR_TAG` / `exclude_providers` / `filters.include_providers` — filter
  providers by display name, base slug (`venice`) or exact endpoint tag (`venice/fp8`).

When a model's API response has fewer providers, tool-owned variants for disappeared providers
are removed. When a model returns HTTP 404 (model no longer exists), tool-owned variants for it
are removed while user variants stay. Empty, malformed, partial responses, timeouts and network
errors **never** remove variants: the model is skipped and the reason is reported.

## Tool configuration

Tool settings live in a separate TOML file (never inside OpenCode configuration):

- Windows: `%LOCALAPPDATA%\opencode-provider-sync\config.toml`
- Linux/macOS: `$XDG_CONFIG_HOME/opencode-provider-sync/config.toml` (or `~/.config/...`)
- Or pass `--settings PATH`. `OPENCODE_PROVIDER_SYNC_HOME` overrides the whole tool home
  (useful for tests/portable setups).

See the fully commented example: [examples/config.toml](examples/config.toml). Main settings:

```toml
config_path = ""                 # optional explicit OpenCode config path
models = []                      # empty = all configured OpenRouter models
exclude_models = []
exclude_providers = []
preferred_providers = ["venice", "together"]
sort = "request_cost"            # name | input | output | request_cost | priority
allow_new_models = false
min_providers = 2
lock_timeout_seconds = 10.0

[filters]
# min_context = 32000
# max_input_price_per_million = 2.0
# max_output_price_per_million = 10.0
require_tools = false
require_reasoning = false
require_parameters = []
quantizations = []
include_unavailable = false
include_providers = []

[cost]
input_tokens = 10000
output_tokens = 2000

[routing]
allow_fallbacks = false
include_auto_variant = true

[cache]
enabled = true
ttl_hours = 6.0
allow_stale_updates = false

[network]
timeout_seconds = 20.0
retries = 3
backoff_base_seconds = 1.0
backoff_max_seconds = 30.0
max_concurrency = 4

[backups]
keep = 10
# dir = ""

[logging]
level = "INFO"
# file = ""

[schedule]
time = "08:00"
task_name = "OpenCodeProviderSync"
```

### Filters and sorting

All filtering uses only fields returned by the public OpenRouter API; nothing is invented:

- provider name / endpoint tag (`include_providers`, `exclude_providers`);
- effective input/output price per token (including API `discount`, displayed per million tokens);
- tool calling (`"tools"` in `supported_parameters`), reasoning (`reasoning` /
  `include_reasoning` / `reasoning_effort`);
- context length (`context_length`);
- required supported parameters (`require_parameters`);
- quantization (`quantizations`, e.g. `fp8`, `fp16`, `int4`; `unknown` is the API's own value);
- endpoint availability: by default `status != 0` endpoints are skipped; set
  `include_unavailable = true` to include them.
- Data-retention/ZDR policy is **not** present in the public endpoints response, so no such
  filter is offered.

Sorting: `name`, `input` (input token price), `output` (output token price), `request_cost`
(default), `priority` (user list first, then request cost). Estimated request cost uses
`cost.input_tokens` and `cost.output_tokens` (defaults 10 000 / 2 000) and adds the endpoint's
per-request price if reported. Real cost can differ because of prompt caching, reasoning tokens,
long-context/tier overrides, images/audio and other tariffs. `list-providers` never claims any
provider is the fastest or most reliable; it may show API-provided uptime data only.

## Backups and restore

- Backups are created before every configuration change (and by `backup`).
- Storage: `%LOCALAPPDATA%\opencode-provider-sync\backups\<target-id>\` on Windows, or
  `$XDG_STATE_HOME/opencode-provider-sync/backups/<target-id>/` on POSIX (private `0700`
  directory, `0600` files where supported).
- File names contain a timestamp; each backup has a `.meta.json` manifest with SHA-256, size,
  target, reason and an ownership-state snapshot. Last 10 copies are kept by default
  (`backups.keep`).
- A new copy is not created when the current configuration bytes are identical to the newest
  backup (the manifest's state snapshot is refreshed if needed).
- `restore` verifies the manifest and SHA-256, validates that the backup is valid OpenCode
  JSONC, shows a redacted diff with `--diff`, requires `--yes` in non-interactive mode, creates a
  safety backup of the current configuration and restores the matching ownership state. Corrupt
  backups abort without touching the configuration.
- Backups can contain secrets. Do not put them in Git, public folders or cloud sync.

## Caching, offline mode and network errors

- API responses are cached per resource under `%LOCALAPPDATA%\opencode-provider-sync\cache`
  (or `$XDG_CACHE_HOME/opencode-provider-sync`). Cache contains only public API data.
- TTL default is 6 hours (`cache.ttl_hours`). Fresh cache is used without network requests;
  `--no-cache` disables cache reads and writes.
- `--offline` performs no network requests. With fresh cache it works normally. An **expired**
  cache is used for updates only with explicit permission (`--allow-stale-cache` or
  `cache.allow_stale_updates = true`); otherwise the model is skipped and existing variants stay.
- Requests are limited to `https://openrouter.ai`, have timeouts, response size limits and
  limited concurrency (`network.max_concurrency`), retries with exponential backoff and jitter for
  timeouts/network errors/HTTP 408/429/5xx, and `Retry-After` support.

## Scheduled updates

Automatic updates are optional and never installed without consent.

- `opencode-provider-sync install-schedule` (asks for confirmation; use `--yes` non-interactively,
  `--time HH:MM`, `--task-name NAME`, `--dry-run` to preview).
- Windows: creates a per-user Task Scheduler task (`schtasks.exe`, no admin) running
  `opencode-provider-sync update --yes --quiet --config <selected config>` daily at 08:00 local
  time by default. The task runs when the user is logged on. The installer can add it via
  `install.ps1 -WithSchedule`.
- Linux: adds a marked crontab entry; macOS: creates a `launchd` LaunchAgent in
  `~/Library/LaunchAgents`. Logs go to the tool's log directory (`scheduled-update.log`).
- `uninstall-schedule` removes it. `status` shows whether it is installed.
- Scheduled runs keep all safety checks: lock, validation, backup, conflict detection, no stale
  deletion without permission, and no interactive prompts (`--yes`).

## Security model

See [SECURITY.md](SECURITY.md) for details. Key points:

- Only official OpenRouter HTTPS endpoints are contacted; redirects to other hosts are refused;
  TLS certificates are verified.
- No API key is read, required, stored or transmitted. Configuration contents never leave your
  machine.
- API data is untrusted: strict validation, size limits, no `eval`/`exec`.
- Only tool-owned variants are modified; unknown ownership = user-owned.
- Transactional writes with lock, conflict check, verified backup, atomic replace and rollback.
- `--dry-run` writes nothing (no config, backups, state, cache or log file).
- Secrets are redacted from logs and diffs.
- No admin rights; installer does not change PowerShell execution policy; no background tasks
  without consent.

## Known limitations

- Estimated cost does not model caching discounts, reasoning tokens, long-context overrides or
  additional tariffs; it is only an estimate for sorting/display.
- OpenRouter's public endpoints API does not expose data-retention/ZDR policy per endpoint.
- Router/batch/alias models that return an empty `endpoints` list (for example `openrouter/auto`,
  `:batch` variants, some `~...` aliases) get no variants; a warning is shown and existing
  variants are kept. Requests to such models are reported as skipped, not as a critical failure.
- Provider display names come from the API; if a provider changes its display name, the old
  managed variant is removed and a new one added (ownership state follows the id).
- OpenCode configuration is normally reloaded automatically; if variants do not appear
  immediately, restart/reload OpenCode. The tool never terminates OpenCode.
- Backups are unencrypted copies; protect the per-user data directory and disk.
- Live tests were run on Windows 11 / Python 3.12; Linux/macOS behaviour is covered by mocked CI
  tests; see the CI matrix for supported Python versions.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Several config files found / "Refusing to choose silently" | Run `discover`, then pass `--config PATH`, choose interactively, or set `config_path` in tool settings. After one successful update with `--config`, the target is remembered. |
| `update` does nothing | No configured OpenRouter models found, or all filtered out by `min_providers`/filters/exclusions. Run `discover`, `list-models`, `list-providers --model ...`, and check `--verbose`. |
| HTTP 429 / timeouts | Increase `network.timeout_seconds`, `network.retries`, `network.backoff_max_seconds`, or reduce `network.max_concurrency`; cached data may be used automatically when fresh. |
| Offline update skipped | Cache is stale. Wait for network or explicitly pass `--allow-stale-cache` (use with care: stale data can remove variants). |
| Variants missing in OpenCode | Confirm `validate` says OK and `status` shows variants; run `opencode --version` (must be 2.2.6+); restart OpenCode; check `providers.openrouter.models.<model>.variants` exists. |
| Name conflict warning | A user-owned variant has the same id as a provider variant. It is never overwritten; rename/remove your variant if you want the tool to manage that id. |
| Restore refused | Backup failed integrity/content validation, or non-interactive restore was run without `--yes`. Check `restore --list` and error output. |
| `opencode-provider-sync` not recognized | Open a new terminal after installation, or add `%LOCALAPPDATA%\opencode-provider-sync\bin` / `~/.local/bin` to `PATH`. |
| Scheduled task not working | Check `status`; on Windows the task runs as the current user when logged on and needs the same user profile. Log output is in the tool's log directory. |

## Development and testing

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\pytest.exe -q
.\.venv\Scripts\ruff.exe check src tests
.\.venv\Scripts\ruff.exe format --check src tests
.\.venv\Scripts\mypy.exe src
```

Optional live public-API test (GET only, no key, no user config):

```powershell
$env:OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION='1'
.\.venv\Scripts\pytest.exe tests\test_integration_openrouter.py -q
```

Tests use mocked API responses and isolated temporary homes; they never modify a real OpenCode
configuration or install real scheduled tasks.

## License and upstream

MIT License. Original project Copyright (c) 2026 Arnaud Mathier
(<https://github.com/Arnaud-Mat/opencode-openrouter-providers>); fork changes Copyright (c) 2026
opencode-provider-sync contributors. See [LICENSE](LICENSE) and [docs/UPSTREAM_AUDIT.md](docs/UPSTREAM_AUDIT.md).
