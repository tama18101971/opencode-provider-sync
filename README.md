# opencode-provider-sync

Safe manager of **OpenRouter provider-choice variants** for **OpenCode 2.2.6+**.

It discovers which upstream providers (endpoints) serve your configured OpenRouter models and
maintains OpenCode variants for provider routing. Since 0.2.0 it can also combine provider routing
with OpenRouter reasoning effort in the **same** variant (for example
`Provider: Fireworks Spot | High`) and limit the number of generated variants so OpenCode Desktop's
variant selector stays usable.

This is an improved, independent fork of
[Arnaud-Mat/opencode-openrouter-providers](https://github.com/Arnaud-Mat/opencode-openrouter-providers)
(MIT). It targets the current OpenCode v2 configuration format and prioritises configuration
safety, security and predictable behaviour on Windows 11 (with Linux/macOS support).

> Русская версия: [README.ru.md](README.ru.md)

## Preview

![OpenCode provider and reasoning effort selector](docs/screen0.jpg)

The tool lets you select the OpenRouter provider and reasoning effort level directly in the
OpenCode interface, without manually editing the JSON configuration. The screenshot shows
reasoning matrix mode with a provider and effort variant selected.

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
- **OpenRouter public API** reachable over HTTPS. No OpenRouter API key is required or used for
  fetching public model/provider metadata. Authorization (API key/login/proxy credentials) for
  actual model requests remains the responsibility of OpenCode and is configured there.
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

To install a downloaded release artifact instead of a checkout (the package is not published on
PyPI):

```bash
python -m pip install opencode_provider_sync-0.2.0-py3-none-any.whl
opencode-provider-sync --version
```

### Desktop GUI (optional)

The desktop GUI is an optional extra for the 0.3.0 development line; the CLI does not depend on
Qt or TOMLKit. From a checkout install it with:

```bash
python -m pip install ".[gui]"
# or from an installed package: pip install "opencode-provider-sync[gui]"
opencode-provider-sync-gui
```

The separate `opencode-provider-sync-gui` entry point is installed even without the extra. If
PySide6 or TOMLKit is missing it prints installation instructions (or shows a native Windows
error dialog when no stderr is attached) and exits with a non-zero code. The shell provides the
six-section navigation window, common target/status/progress/cancel row and built-in Russian and
English startup labels. The overview page performs read-only target discovery and inspection
(global configuration, JSONC/TOML checks, legacy/v2 counts, ownership, cache and schedule status)
with explicit choice for multiple targets; the remaining pages arrive in later 0.3.0 stages. The
first launch and closing the window do not write configuration, preferences, cache, backups or
logs.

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
| `list-providers --model ID [--explain] [--json] [--cache-prices]` | Show filtered endpoints, selection after `max_providers`, favorites, reasoning capability, cache read/write tariffs and why endpoints were excluded/not selected |
| `update [--explain] [--refresh]` | Compute and apply provider (and optional reasoning) variants for selected configured models; `--refresh` bypasses fresh cache |
| `status` | Show target, config validity, ownership state, reasoning mode/limits, backups, cache and schedule status |
| `validate` | Validate the target OpenCode configuration (JSONC + structural checks) |
| `backup [--list]` | Create a backup now (skips only if the newest verified copy has identical config and ownership state) or list backups |
| `restore [BACKUP] [--latest] [--list]` | Verify and restore a backup; supports `--dry-run`, `--diff`, `--yes` |
| `install-schedule` | Install optional daily scheduled update (needs `--yes` in non-interactive mode or confirmation) |
| `uninstall-schedule` | Remove scheduled update |

Common options: `--config PATH`, `--settings PATH`, `--sort {name,input,output,request_cost,priority,cache_read,cache_write}`,
`--exclude-provider PATTERN` (repeatable), `--dry-run`, `--diff`, `--offline`, `--no-cache`,
`--allow-stale-cache`, `--verbose`, `--quiet`, `--yes`, `--lock-timeout SECONDS`, `--help`,
`--version`.

Update/list-model options: `--model ID` (repeatable), `--free-only`, `--exclude-model PATTERN`
(repeatable), and for `update`: `--add-missing` and `--refresh` (ignore fresh cache and fetch
current OpenRouter metadata; cannot be combined with `--offline`); both `list-providers` and
`update` support `--explain` for detailed endpoint decision diagnostics without cluttering the
default output. `list-providers --cache-prices` adds cache read/write tariffs (including a
separate 1-hour write column when published) to the table and extended provider JSON fields.
`update` and `list-providers` also accept `--min-quantization-bits N` (0 disables the minimum) and
`--allow-unknown-quantization` / `--no-allow-unknown-quantization`. Explicit CLI values override
TOML global settings and per-model overrides; these flags are rejected by other commands.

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
- `routing.allow_fallbacks = true` replaces `allow_fallbacks: false` with a soft pin (reasoning
  variants also add `provider.require_parameters = true`).
- `routing.include_auto_variant = false` omits `Provider: Auto (OpenRouter)`.
- In reasoning modes (`fixed`/`matrix`) the variant id gets a ` | Effort` suffix, e.g.
  `Provider: Fireworks Spot | High`, and the variant object contains both
  `"settings": {"reasoning": {"effort": "high"}}` and the endpoint pin in `"body.provider"`.
  `Provider: Auto (OpenRouter) | High` adds `provider.require_parameters = true` so OpenRouter
  routes only to providers that support the request parameters, including reasoning.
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
- `--include-endpoint-tag TAG` / `--exclude-endpoint-tag TAG` / `filters.include_endpoint_tags` /
  `filters.exclude_endpoint_tags` — exact, case-sensitive full endpoint tag lists (repeatable CLI
  flags). They never match provider display names or base slugs (`a` does not match `a/q`); values
  given before and after the command name are merged in argument order, a passed CLI list replaces
  the inherited list, and an explicit empty list in a model override clears the global list.

When a model's API response has fewer providers, tool-owned variants for disappeared providers
are removed. When the exact requested model endpoint returns HTTP 404 (model no longer exists),
tool-owned variants for it are removed while user variants stay; a 404 from another or redirected
resource is treated as an error and keeps variants. Empty, malformed, partial or ambiguous
responses (including duplicate JSON keys, invalid/contradictory `Content-Length`, questionable
cached fields or incomplete metadata), timeouts and network errors **never** remove or replace
variants: the affected model is skipped and its ownership state is preserved while independent
models still update, and the reason is reported.

## Tool configuration

Tool settings live in a separate TOML file (never inside OpenCode configuration):

- Windows: `%LOCALAPPDATA%\opencode-provider-sync\config.toml`
- Linux/macOS: `$XDG_CONFIG_HOME/opencode-provider-sync/config.toml` (or `~/.config/...`)
- Or pass `--settings PATH`. `OPENCODE_PROVIDER_SYNC_HOME` overrides the whole tool home
  (useful for tests/portable setups).

**Compatibility note:** `filters.include_endpoint_tags` and `filters.exclude_endpoint_tags` are
new TOML keys. Version 0.2.0 rejects them as unknown settings, so a settings file using these keys
cannot be loaded by 0.2.0; update all invocations, including the command/package used by a
scheduled task, before adding the keys. Old TOML without these keys keeps working unchanged.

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
max_providers = 0                 # 0 = unlimited; endpoint limit after filtering/sorting
max_variants = 0                  # 0 = unlimited; generated managed variants including Auto
always_include_providers = []     # reserved endpoints within max_providers
lock_timeout_seconds = 10.0

[filters]
# min_context = 32000
# max_input_price_per_million = 2.0
# max_output_price_per_million = 10.0
require_tools = false
require_reasoning = false
require_parameters = []
quantizations = []
min_quantization_bits = 0        # 0 = disabled; exact whitelisted labels only
allow_unknown_quantization = false
include_unavailable = false
include_providers = []
include_endpoint_tags = []       # exact full tags, case-sensitive; empty = all
exclude_endpoint_tags = []       # exact full tags; wins over include_endpoint_tags

[cost]
input_tokens = 10000
output_tokens = 2000
# Percent of input tokens read from / written to the standard prompt cache.
# Both default to 0; their sum must not exceed 100. Example: 99.88 / 0.
cache_read_percent = 0
cache_write_percent = 0

[routing]
allow_fallbacks = false
include_auto_variant = true

[reasoning]
mode = "disabled"                 # disabled (v0.1 behaviour) | fixed | matrix
default_effort = "high"           # none | minimal | low | medium | high | xhigh | max
efforts = ["low", "high", "max"]  # used by matrix mode; duplicates are removed
unsupported_policy = "skip"       # skip | include_unknown | error

# Optional per-model overrides; unspecified fields inherit global settings.
# [model_overrides."deepseek/deepseek-v4.1-flash-1214"]
# max_providers = 5
# always_include_providers = ["fireworks/spot"]
# [model_overrides."deepseek/deepseek-v4.1-flash-1214".filters]
# min_context = 1000000
# require_reasoning = true
# include_endpoint_tags = ["fireworks/spot"]
# exclude_endpoint_tags = []
# [model_overrides."deepseek/deepseek-v4.1-flash-1214".reasoning]
# mode = "matrix"
# efforts = ["high", "max"]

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
scheduled_max_bytes = 1048576    # rotate scheduled-update.log at 1 MiB
scheduled_backup_count = 3       # keep 3 archive files (.1 ... .3)

[schedule]
time = "08:00"
task_name = "OpenCodeProviderSync"
```

### Filters and sorting

All filtering uses only fields returned by the public OpenRouter API; nothing is invented:

- provider name / endpoint tag patterns (`include_providers`, `exclude_providers`);
- exact endpoint tag lists (`filters.include_endpoint_tags`, `filters.exclude_endpoint_tags`):
  values are trimmed and compared to the normalized `endpoint.tag` strictly as strings, including
  case; provider names and base slugs are not considered (`a` never matches `a/q`). All existing
  filters still apply, include is an allow-list when non-empty, exclude wins on conflicts, and
  configured tags absent from the API response are reported separately (even for an empty
  endpoints response) while staying in settings until explicitly removed. The old
  `provider_matches` behavior is unchanged and independent. CLI lists replace the corresponding
  effective settings list; `--include-endpoint-tag` and `--exclude-endpoint-tag` are repeatable and
  values given before and after the command name are merged in argument order;
- effective input/output price per token (including API `discount`, displayed per million tokens);
- tool calling (`"tools"` in `supported_parameters`), reasoning (`reasoning` /
  `include_reasoning` / `reasoning_effort`);
- context length (`context_length`);
- required supported parameters (`require_parameters`);
- quantization: exact `quantizations` (e.g. `fp8`, `fp16`, `int4`; `unknown` is the API's own
  value) and independent minimum bit width `min_quantization_bits` (0 = disabled). Only exact
  whitelisted labels are recognized after trimming and case folding: `fp32`; `fp16`/`bf16`;
  `fp8`/`mxfp8`/`int8`/`q8`; `fp6`/`int6`/`q6`; `fp4`/`mxfp4`/`nvfp4`/`int4`/`q4`;
  `int3`/`q3`; `int2`/`q2`. No bit width is guessed from digits, provider names, tags or model
  names; mixed/unknown formats stay unknown. With `min_quantization_bits > 0`, unknown formats are
  excluded unless `allow_unknown_quantization = true`, while known formats below the minimum stay
  excluded. FP8 and INT8 are equal only in bit width, not quality; exact matching remains
  unchanged. Both filters apply independently and accumulate their exclusion reasons; any
  non-negative integer minimum is accepted (values above 32 warn about an empty result). Local
  filters never constrain the Auto variant's OpenRouter-side routing;
- endpoint availability: by default `status != 0` endpoints are skipped; set
  `include_unavailable = true` to include them.
- Data-retention/ZDR policy is **not** present in the public endpoints response, so no such
  filter is offered.

Sorting: `name`, `input` (input token price), `output` (output token price), `request_cost`
(default), `priority` (user list first, then request cost), `cache_read` and `cache_write`
(effective cache read / standard cache write tariff; unknown prices sort last). Estimated request
cost uses `cost.input_tokens` and `cost.output_tokens` (defaults 10 000 / 2 000), the optional
`cost.cache_read_percent` / `cost.cache_write_percent` shares (defaults 0 / 0; the remaining input
is billed at the regular input price) and adds the endpoint's per-request price if reported.
A positive share without the required tariff makes the estimate unknown (`n/a`); an hour-long
cache-write tariff is shown separately and never substitutes for the standard write tariff. Real
cost can differ because of reasoning tokens, long-context/tier overrides, images/audio and other
tariffs. `list-providers` never claims any provider is the fastest or most reliable; it may show
API-provided uptime data only.

## Choosing provider and reasoning effort together

OpenCode 2.2.6 has one shared variant selector per model. Its built-in variants (`Default`,
`None`, `Low`, `High`, `Max`, ...) are generated from the model's `capabilities.reasoning`
metadata in models.dev and, for the OpenRouter provider package, are expressed as
`settings.reasoning.effort` / `settings.reasoning.enabled` / `settings.reasoning.max_tokens`.
`Default` means "no variant" and sends neither a reasoning effort nor a provider pin. Custom
variants are appended to that list; a custom variant with the same id as a built-in variant
merges into it. Managed ids always start with `Provider: ` and never use built-in ids, so user and
built-in variants cannot be shadowed.

OpenCode deep-merges a variant's `settings` over the model's settings and merges `body` overlays
into the request body. Verified with a local capture server and OpenCode CLI 2.2.6: a variant with
`"settings": {"reasoning": {"effort": "high"}}` and
`"body": {"provider": {"only": ["tag"], "allow_fallbacks": false}}` produces one outgoing
`POST /api/v1/chat/completions` request containing the right model id, `provider.only`,
`provider.allow_fallbacks` and `reasoning.effort`. The tool therefore writes
`settings.reasoning` (the native OpenRouter provider option used by OpenCode itself) instead of a
raw `body.reasoning` override.

### Reasoning modes

```toml
[reasoning]
mode = "disabled"           # default: v0.1 behaviour, no reasoning parameter is written
default_effort = "high"     # used by fixed mode
efforts = ["low", "high", "max"]  # used by matrix mode
unsupported_policy = "skip" # skip | include_unknown | error
```

- `disabled` — unchanged v0.1 ids (`Provider: Venice`) and request bodies; fully backward compatible.
- `fixed` — one variant per eligible endpoint using `default_effort`, e.g.
  `Provider: StepFun | High`, `Provider: Fireworks Spot | High`, `Provider: Auto (OpenRouter) | High`.
- `matrix` — one variant per endpoint and requested effort, e.g.
  `Provider: StepFun | Low`, `Provider: StepFun | High`, `Provider: StepFun | Max`, plus Auto
  variants. Unsupported combinations are not generated.

Effort values are validated: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`.
`xhigh` is rendered as `XHigh` in variant ids. Duplicate efforts are removed in order; an empty
`efforts` list is rejected with a settings error (use `mode = "disabled"` to turn reasoning off).

### Capability handling

The tool distinguishes three states using the public models catalog
(`GET /api/v1/models` → optional `reasoning` object with `supported_efforts`, `mandatory`,
`default_effort`, ...) **and** the endpoint's `supported_parameters`:

- **supported** — the endpoint accepts `reasoning`/`reasoning_effort` and the model metadata
  confirms the requested effort (or `supported_efforts: null`, meaning all gateway efforts are
  accepted, unless `mandatory: true` and effort is `none`).
- **unsupported** — the endpoint does not accept reasoning parameters, the model metadata
  excludes the effort, the model does not expose effort selection, or `none` is requested for a
  mandatory-reasoning model.
- **unknown** — endpoint support exists but model reasoning metadata is missing/unusable.

The requested effort is never silently substituted, and an endpoint is never silently replaced by
another provider inside a pinned variant. `unsupported_policy` controls handling:

- `skip` (default) — omit unsupported/unknown combinations and excluded endpoints with warnings
  (use `list-providers --explain` for per-endpoint details).
- `include_unknown` — generate variants for **unknown** support (still never for confirmed
  unsupported). For Auto variants `require_parameters: true` remains enabled.
- `error` — fail that model's update (exit code 1, no changes for that model, existing variants
  and ownership state kept) when a filtered endpoint or Auto cannot satisfy a requested effort.

If fetching the model catalog fails while reasoning is enabled, affected models fail safely and
keep their existing variants; the error is reported. If metadata is simply absent for a model,
its reasoning support is `unknown` and follows the policy above.

Reasoning `none` is sent as `reasoning.effort = "none"` (the documented OpenRouter way to disable
reasoning). Models marked `mandatory: true` never receive `none`. Note that variant `settings` are
deep-merged over model-level settings by OpenCode; if you set conflicting model-level
`settings.reasoning` keys (for example `enabled: false` or `max_tokens`), those keys may remain
merged together. Keep reasoning settings in variants/tool configuration.

### Auto variant and `require_parameters`

`Provider: Auto (OpenRouter) | High` keeps `{"provider": {"sort": "price"}}` and adds
`"require_parameters": true`; OpenRouter then routes only to providers supporting all request
parameters (including `reasoning`). Pinned variants with `routing.allow_fallbacks = true` also set
`require_parameters: true` so a fallback cannot silently drop reasoning support.

**Auto limitations:** Auto is OpenRouter-side routing over all providers eligible for the model.
Local tool filters (`include_providers`, `exclude_providers`, `include_endpoint_tags`,
`exclude_endpoint_tags`, `min_context`, quantization, `max_providers`) are not sent to OpenRouter
and are not enforced by an Auto variant; only `require_parameters` is enforced server-side. Use
pinned variants when local constraints are mandatory.

## Limits, favorites and per-model overrides

### Limits

- `max_providers = N` — after filtering, reasoning checks and sorting, keep at most `N` provider
  endpoints. `0` or absent means unlimited; negative values are rejected. The Auto variant is not
  counted. Different endpoint tags of the same provider count as separate endpoints. Ties in cost
  are broken deterministically by provider name and endpoint tag.
- `min_providers = N` — at least N provider endpoints must remain selected after filters, reasoning
  checks and limits. Otherwise no managed provider variants (including managed Auto) are generated,
  and previously managed variants for selected endpoints and Auto are removed. Public preview
  decisions use `min_providers_not_met` with the actual selected count and required minimum;
  variants rejected by filters, reasoning or other limits keep their own reason, endpoints still
  present in the API response are never marked absent, and user variants are preserved.
- `min_providers` vs `max_providers`: if `max_providers > 0` and `max_providers < min_providers`,
  the model update fails with a clear constraint conflict (exit code 1) and writes nothing for
  that model.
- `max_variants = M` — caps generated managed variants per model, including Auto variants. `0` or
  absent means unlimited. User variants are never removed to satisfy the cap. Built-in OpenCode
  variants are not generated or counted by the tool.
  - Generation is deterministic: endpoints in selected order, efforts in configured order, Auto
    variants last. If the cap truncates variants, a warning lists the dropped ids.
  - Variants of `always_include_providers` are mandatory: if they alone exceed `max_variants`, or
    truncation would leave fewer provider endpoints than `min_providers`, the model update fails
    with a constraint conflict instead of silently dropping mandatory variants.
  - If the final list including user variants exceeds `max_variants`, a warning is printed; user
    variants are preserved.
  - Independently of `max_variants`, a warning is emitted when the final managed + user variant
    count exceeds 12, because OpenCode Desktop's variant selector can hide long lists above the
    visible window.

### Provider list semantics

| Setting | Meaning |
| --- | --- |
| `filters.include_providers` (or override `include_providers`) | Allow-list: only matching endpoints pass filters |
| `exclude_providers` | Deny-list; wins over allow-list and favorites |
| `filters.include_endpoint_tags` | Exact case-sensitive full tag allow-list; empty means all |
| `filters.exclude_endpoint_tags` | Exact case-sensitive full tag deny-list; wins over include and favorites |
| `preferred_providers` | Priority order used by `sort = "priority"` |
| `always_include_providers` | Favorite endpoints that reserve a slot within `max_providers` |

`always_include_providers` matches provider display name, base slug or exact endpoint tag (same
matching as filters, case-insensitive), never duplicates an endpoint, counts toward
`max_providers`, and **never bypasses** include/exclude lists, context/price/tools/reasoning
filters or reasoning capability checks. If a favorite is unavailable, filtered out, lacks
reasoning support or exceeds `max_providers`, a warning/conflict explains why; if eligible
favorites exceed `max_providers`, the model update fails without changing configuration.

### Per-model overrides

`[model_overrides."<config-key-or-api-model-id>"]` supports overriding `max_providers`,
`max_variants`, `sort`, `include_providers` (top-level alias or under `.filters`, never both),
`exclude_providers`, `preferred_providers`, `always_include_providers`, `.filters` (including
`include_endpoint_tags`, `exclude_endpoint_tags`, `min_quantization_bits = 0` and
`allow_unknown_quantization = false`, which explicitly cancel inherited lists/limits), `.cost`,
`.routing` and `.reasoning`. Unspecified fields inherit global settings. Explicit lists
**replace** the global list; an explicit empty list `[]` clears it (for example
`exclude_providers = []`, `include_endpoint_tags = []` or `always_include_providers = []`).
CLI endpoint-tag flags replace the corresponding effective list after the model override; passing
an empty flag value (`--include-endpoint-tag ""`) explicitly clears it. `reasoning.efforts = []` is
rejected because matrix mode needs at least one effort. Unknown keys and wrong types are rejected
when settings are loaded. If both the config key and API model id map to conflicting override
entries, an error is reported.

### Deterministic pipeline

1. Load global settings; 2. resolve effective settings for the model (`model_overrides`);
3. fetch endpoint metadata (and model reasoning metadata when reasoning is enabled);
4. normalize/validate API data; 5. apply provider, exact endpoint-tag and compatibility filters;
6. check reasoning capabilities (supported/unsupported/unknown); 7. sort with deterministic
tie-breaks; 8. reserve favorite endpoint slots; 9. apply `max_providers`; 10. generate provider
reasoning variants; 11. generate Auto variants; 12. apply `max_variants` (mandatory favorites
protected); 13. check `min_providers`/`max_providers` and user-variant id conflicts; 14. build the
update plan; 15. lock, backup, compare-before-write, atomically write and update ownership state.

### Ready-made configuration examples

1. **v0.1.0-compatible defaults** — omit `[reasoning]` (or `mode = "disabled"`), keep
   `max_providers = 0`, `max_variants = 0`.
2. **Budget agent programming**

```toml
sort = "request_cost"
min_providers = 2
max_providers = 6
max_variants = 12
[filters]
min_context = 524288
require_tools = true
require_reasoning = true
[cost]
input_tokens = 50000
output_tokens = 10000
[reasoning]
mode = "disabled"
```

3. **Fixed High reasoning**

```toml
max_providers = 6
always_include_providers = ["fireworks/spot"]
[reasoning]
mode = "fixed"
default_effort = "high"
```

4. **Matrix High and Max**

```toml
max_providers = 4
max_variants = 10
[reasoning]
mode = "matrix"
efforts = ["high", "max"]
```

5. **Automatic cheapest endpoints**

```toml
sort = "request_cost"
min_providers = 2
max_providers = 5
[reasoning]
mode = "disabled"
```

6. **Keep Fireworks Spot among favorites**

```toml
sort = "request_cost"
max_providers = 6
always_include_providers = ["fireworks/spot"]
[reasoning]
mode = "fixed"
default_effort = "high"
```

7. **Per-model settings for several models**

```toml
max_providers = 6
max_variants = 12
[reasoning]
mode = "fixed"
default_effort = "high"

[model_overrides."deepseek/deepseek-v4.1-flash-1214"]
max_providers = 5
always_include_providers = ["fireworks/spot"]
[model_overrides."deepseek/deepseek-v4.1-flash-1214".filters]
min_context = 1000000
require_reasoning = true
[model_overrides."deepseek/deepseek-v4.1-flash-1214".reasoning]
mode = "matrix"
efforts = ["high", "max"]
```

Use `opencode-provider-sync list-providers --model ID --explain` to inspect filter/selection
decisions and reasoning support before updating.

## Backups and restore

- Backups are created before every configuration change (and by `backup`).
- Storage: `%LOCALAPPDATA%\opencode-provider-sync\backups\<target-id>\` on Windows, or
  `$XDG_STATE_HOME/opencode-provider-sync/backups/<target-id>/` on POSIX (private `0700`
  directory, `0600` files where supported).
- File names contain a timestamp; each backup has a `.meta.json` manifest with SHA-256, size,
  target, reason, schema, state-presence flag and an ownership-state snapshot. Last 10 copies are
  kept by default (`backups.keep`). Verification checks the manifest fields, target, schema, state
  flag, sizes and hashes of both configuration and ownership state against the actual files. Copy
  listings show the manifest reason only for verified tool values (`manual`, `pre-update`,
  `pre-restore`); unverified manifests and unknown reasons use neutral placeholders without
  modifying the stored copy or manifest.
- A new copy is not created only when the newest verified copy has identical configuration bytes
  **and** identical ownership state. The same configuration with a different state creates a
  separate copy; automatic backups never rewrite or refresh an earlier manual copy or its
  manifest.
- Retention removes only verified tool-created copies for this target that are also restorable
  (strict manifest, target, state and OpenCode JSONC checks), and only after the operation
  succeeds. Emergency copies of broken documents are kept and flagged as not restorable in
  `restore --list`/`backup --list`, but they do not count toward `keep` and never displace a
  restorable copy; with `keep=1`, a corrupt, unparseable or failed new copy never deletes the last
  restorable copy. Foreign files, manifests that fail verification and copies referenced by an
  unfinished recovery are preserved. Automatic cleanup is skipped while a recovery marker exists.
- `restore` verifies the manifest, schema, target, configuration and stored ownership state,
  validates that the backup is valid OpenCode JSONC, shows a redacted diff with `--diff`,
  requires `--yes` in non-interactive mode, creates a safety backup of the current
  configuration/state pair and restores the matching ownership state. Success is reported only
  after both configuration and ownership state are confirmed; matching configuration bytes alone
  are not enough, so a mixed pair restores the expected state. Corrupt, inconsistent or
  non-restorable backups abort without touching the working pair. `restore --latest` selects
  only the newest copy; if it is unsuitable, the command reports a clear error suggesting
  `restore --list` and explicit selection by verified backup name instead of silently skipping
  it.
- A legacy backup without a trustworthy `state_present` flag does not transfer old ownership:
  restoring a different document resets ownership by removing the current ownership state and
  preserves the original config/state pair in the pre-restore safety backup; if the current state
  cannot be reset safely, restore stops before writing. A legacy restore whose configuration
  already matches stays a no-op. After a legacy reset, the next update treats restored variants
  as user-owned because no ownership proof exists.
- A pending recovery marker keeps normal updates blocked. Its message points to `restore --list`
  with the same `--config`/`--settings` arguments and to explicit restoration by verified backup
  name (`restore <backup-name> --config ... --yes` with the same target and settings). If no
  restorable verified backup exists, or the current ownership state is untrusted and restore would
  have to replace or remove it, it reports that recovery remains blocked and requires manual
  inspection of the configuration, ownership state and recovery marker instead of promising a
  restore. There is no separate "accept current file" CLI command and the message does not suggest
  deleting the marker; a full automatic crash-recovery protocol is out of scope for this release.
- Backups are unencrypted byte-for-byte copies and can contain sensitive data, including API keys
  and other credentials present in the OpenCode configuration. Do not put them in Git, public
  folders or cloud sync; protect the per-user data directory and disk.

## Caching, offline mode and network errors

- API responses are cached per resource under `%LOCALAPPDATA%\opencode-provider-sync\cache`
  (or `$XDG_CACHE_HOME/opencode-provider-sync`). Cache contains only public API data.
- TTL default is 6 hours (`cache.ttl_hours`). Fresh cache is used without network requests;
  `--no-cache` disables cache reads and writes.
- `update --refresh` bypasses a fresh cache entry, performs validated GET requests and updates the
  cache and its timestamp only after a successful checked response. A failed refresh keeps the
  previous cached snapshot and timestamp and never marks old data as fresh. `--refresh` cannot be
  combined with `--offline`, and `--dry-run` / `--no-cache` perform the refresh without cache
  writes.
- `--offline` performs no network requests. With fresh cache it works normally. An **expired**
  cache is used for updates only with explicit permission (`--allow-stale-cache` or
  `cache.allow_stale_updates = true`); otherwise the model is skipped and existing variants stay.
  Explicit `--offline` keeps the snapshot semantics; a stale catalog fallback after a network error
  is not trusted for dependent `--free-only` or reasoning models, whose variants and ownership
  state are preserved instead of being removed or replaced.
- Requests are limited to `https://openrouter.ai`, have timeouts, response size limits and
  limited concurrency (`network.max_concurrency`), retries with exponential backoff and jitter for
  timeouts/network errors/HTTP 408/429/5xx, and `Retry-After` support.

## Scheduled updates

Automatic updates are optional and never installed without consent.

- `opencode-provider-sync install-schedule` (asks for confirmation; use `--yes` non-interactively,
  `--time HH:MM`, `--task-name NAME`, `--dry-run` to preview). Re-running it is idempotent and
  updates an already registered task in place.
- Windows: creates a per-user Task Scheduler task running
  `opencode-provider-sync update --yes --quiet --config <selected config>` daily at 08:00 local
  time by default. No administrator rights or stored user password are required. The task runs as
  the current user with **Interactive** logon and **LeastPrivilege**; the installer can add it via
  `install.ps1 -WithSchedule`.
- Linux: adds a marked crontab entry; macOS: creates a `launchd` LaunchAgent in
  `~/Library/LaunchAgents`.
- `uninstall-schedule` removes it (repeated removal is a successful no-op). `status` shows whether
  it is installed and where the scheduled-update log is.
- Scheduled runs keep all safety checks: lock, validation, backup, conflict detection, no stale
  deletion without permission, and no interactive prompts (`--yes`).

### Windows Task Scheduler reliability settings

`install-schedule` uses Windows PowerShell 5.1 ScheduledTasks cmdlets
(`Register-ScheduledTask`, `Get-ScheduledTask`, `Unregister-ScheduledTask`) with static scripts
and values passed through environment variables (no shell interpolation and no command injection).
`--dry-run` makes no system changes. The registered task has these settings by default:

| Setting | Value | Effect |
| --- | --- | --- |
| LogonType | Interactive | Runs only while the current user is logged on; no stored password, no admin |
| RunLevel | LeastPrivilege | No elevation |
| StartWhenAvailable | `true` | A missed daily run starts after the computer is powered on and the user logs in |
| WakeToRun | `false` | The task never wakes the computer |
| DisallowStartIfOnBatteries | `false` | Updates may start on battery |
| StopIfGoingOnBatteries | `false` | An update may finish after switching to battery |
| MultipleInstances | `IgnoreNew` | Concurrent runs are not started; the update file lock also protects changes |
| ExecutionTimeLimit | `PT15M` | Task Scheduler stops a run after 15 minutes |
| RestartOnFailure | 3 attempts, `PT5M` interval | Failed runs (non-zero exit code) are retried up to 3 times, 5 minutes apart |

**Missed runs / interactive logon limitations:** because the task uses interactive logon, nothing
runs while no user is logged in (for example before first logon or on a locked/unattended machine
with no session). A missed run starts after the next user logon; Windows may delay it by a short
time depending on system load and Task Scheduler policy. It is not a service and does not wake the
computer. Tasks installed by older versions must be re-registered with
`opencode-provider-sync install-schedule --yes` to receive these settings.

**Time limit and retries:** if a run exceeds 15 minutes, Task Scheduler terminates the process.
The OS releases the advisory file lock, the atomic write leaves either the old or the verified new
configuration (never a partial file), and a backup made before writing remains available. An
orphaned temp file or lock file is harmless and is ignored by the next run. Temporary API/network
errors return a non-zero exit code (1), which triggers the bounded 3×5-minute Task Scheduler retry;
successful updates and "no changes" runs return 0 and are not retried. Network-level retries
(`network.retries`) are separate and also bounded.

### Persistent scheduled-update log

Every non-dry-run `update` invocation (including scheduled runs) appends a summary to:

- Windows: `%LOCALAPPDATA%\opencode-provider-sync\logs\scheduled-update.log`
- Linux/macOS: `$XDG_STATE_HOME/opencode-provider-sync/logs/scheduled-update.log`
- With `OPENCODE_PROVIDER_SYNC_HOME`: `<home>/logs/scheduled-update.log`

Each entry records start and finish date/time with timezone, program version, result, exit code,
duration, models processed, added/changed/removed variants, no-changes message, cache usage
(cache-fresh/cache-stale/network), target path, warnings and errors. The log is redacted with the
same secret redaction as other logs (API keys, tokens, passwords, authorization headers and
configuration contents are not logged). `--quiet` suppresses console output only; it does not
suppress this file. `--dry-run` writes no log file and changes nothing.

The log is rotated automatically: default maximum size 1 MiB
(`logging.scheduled_max_bytes`) and 3 archive files (`logging.scheduled_backup_count`, names
`scheduled-update.log.1` ... `.3`). Older archives are removed, so the log cannot grow without
bound. On Windows the task writes to the same file; cron/launchd redirect their console streams to
`/dev/null` instead of creating a second unbounded log. `status` prints the log path and the last
recorded result (`finished=..., result=..., exit_code=...`).

## Security model

See [SECURITY.md](SECURITY.md) for details. Key points:

- Only official OpenRouter HTTPS endpoints are contacted; redirects to other hosts are refused;
  TLS certificates are verified.
- No API key is read, required, stored or transmitted for metadata requests. Configuration
  contents never leave your machine. Authorization of model inference requests is handled by
  OpenCode, not by this tool.
- API data is untrusted: strict validation, size limits, no `eval`/`exec`.
- Only tool-owned variants are modified; unknown ownership = user-owned.
- Ownership state is parsed strictly for live updates and backups; duplicate keys, relative/foreign
  targets and malformed variant specs/tag pins are rejected, and ownership requires a variant id
  and pin/settings structure that the generator can actually produce (mandatory `Provider: `
  label, single pin equal to the tag, boolean `allow_fallbacks`, consistent reasoning/Auto shapes,
  and no pinned label that case-insensitively equals the reserved Auto label). A manual variant is
  not treated as managed just because its body looks like a pin; untrusted state is never
  overwritten, and its diagnostics do not quote untrusted variant ids. Planning uses the measured
  config/state snapshot bytes, and alias key conflicts with a requested API model id are refused
  before any network request or write.
- Transactional writes with lock, conflict check, verified backup, atomic replace and rollback.
- Tool settings TOML (standard, `--settings`, or the real path recorded in a supplied
  `FileVersion`) and the target configuration are rejected before opening conflicting logs,
  rotating logs, acquiring conflicting locks or changing service files when either path collides
  (normalized/real paths, `samefile`) with the target, ownership state, last-target file,
  target/backup lock, recovery marker, configured log or scheduled-update log and its rotation
  slots. If saving the last-target selection fails after a confirmed update/restore,
  the applied result and exit code stay successful and a safe warning is reported instead of hiding
  the failure.
- `--dry-run` writes nothing (no config, backups, state, cache or log file).
- Secrets, `{env:...}`/`{file:...}` references and control characters are redacted from previews,
  errors, logs and diffs, including the persistent rotating `scheduled-update.log`. Diff projections
  show variant fields only when ownership is confirmed for that side of the comparison, and public
  preview decisions omit identifiers of unowned variants while managed decisions stay informative;
  damaged manifests and HTTP errors expose only safe fields/codes.
- No admin rights; installer does not change PowerShell execution policy; no background tasks
  without consent; scheduled-update logs are bounded by size and archive count.

## Known limitations

- Estimated cost models configured cache read/write input shares and the reported standard cache
  tariffs, but not reasoning tokens, one-hour cache writes, long-context overrides or additional
  tariffs; it is only an estimate for sorting/display.
- OpenRouter's public endpoints API does not expose data-retention/ZDR policy per endpoint.
- Router/batch/alias models that return an empty `endpoints` list (for example `openrouter/auto`,
  `:batch` variants, some `~...` aliases) get no variants; a warning is shown and existing
  variants are kept. Requests to such models are reported as skipped, not as a critical failure.
- Reasoning capability metadata comes from the public `/models` catalog and endpoint
  `supported_parameters`; per-endpoint effort-level nuances not exposed by OpenRouter are not
  invented. Unknown support follows `reasoning.unsupported_policy` (default `skip`).
- Auto variants use OpenRouter-side routing and `require_parameters: true`; local tool filters and
  `max_providers` do not constrain Auto routing. Pinned reasoning variants rely on the API's
  capability metadata.
- `max_variants` counts only tool-generated variants; built-in OpenCode variants generated from
  models.dev capabilities are not visible to the tool and are not counted.
- Variant `settings` are deep-merged by OpenCode over model-level settings; conflicting model-level
  reasoning keys are not removed by the tool.
- Provider display names come from the API; if a provider changes its display name, the old
  managed variant is removed and a new one added (ownership state follows the id).
- OpenCode configuration is normally reloaded automatically; if variants do not appear
  immediately, restart/reload OpenCode. The tool never terminates OpenCode.
- Backups are unencrypted copies and may contain sensitive data (including API keys); protect the
  per-user data directory and disk.
- Windows scheduled updates require an interactive user logon (no password stored, no admin); a
  missed run may start with a delay after logon, and the task never wakes the computer. Runs are
  limited to 15 minutes and retried at most 3 times, 5 minutes apart, on non-zero exit.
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
| Scheduled task not working | Check `status` (installed/not installed and access-denied errors are distinguished) and `scheduled-update.log` in the tool's log directory (path is printed by `status`). On Windows the task runs interactively as the current user after logon and needs the same user profile. Re-run `install-schedule --yes` after upgrading to apply the current task settings. |
| Scheduled update log missing | Only non-dry-run `update` runs write it; `--dry-run` writes nothing. Check the log path in `status` and disk permissions; failures to write the log do not break an update. |
| Windows status says `status unavailable (Access denied ...)` | Task Scheduler refused access to the task/user; run as the same user that installed the task and check Task Scheduler permissions. Errors are no longer reported as "not installed". |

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

CLI checks run without GUI extras and ignore `tests/gui`; the full GUI checks use a separate
environment with `.[dev,gui,gui-test]`:

```powershell
python -m venv .venv-gui
.\.venv-gui\Scripts\python.exe -m pip install -e ".[dev,gui,gui-test]"
$env:QT_QPA_PLATFORM = "offscreen"
$env:PYTEST_QT_API = "pyside6"
.\.venv-gui\Scripts\python.exe -m pytest -q -m "not integration"
```

Tests use mocked API responses and isolated temporary homes; they never modify a real OpenCode
configuration or install real scheduled tasks.

## Reporting issues and security

- Bug reports and feature requests: open an issue at
  <https://github.com/tama18101971/opencode-provider-sync/issues> using synthetic configuration and
  no secrets, API keys, cookies, session tokens or personal paths.
- Security vulnerabilities: follow [SECURITY.md](SECURITY.md) and report privately instead of
  opening a public issue with exploit details or real configuration files.

## License and upstream

MIT License. Original project Copyright (c) 2026 Arnaud Mathier
(<https://github.com/Arnaud-Mat/opencode-openrouter-providers>); fork changes Copyright (c) 2026
opencode-provider-sync contributors. See [LICENSE](LICENSE) and [docs/UPSTREAM_AUDIT.md](docs/UPSTREAM_AUDIT.md).
