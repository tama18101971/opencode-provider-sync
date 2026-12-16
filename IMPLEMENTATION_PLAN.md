# Implementation Plan — opencode-provider-sync 0.1.0

## 1. Research results (completed)

- Upstream: `Arnaud-Mat/opencode-openrouter-providers`, 2 commits (Sep 2026), MIT.
- Upstream writes deprecated OpenCode v1 `provider.openrouter.models.<model>.variants` objects
  (`{ "Venice": { "provider": { "only": [...], "allow_fallbacks": false } } }`).
- OpenCode **2.2.6** (verified on Windows 11 with an isolated HOME and a local capture server):
  - current configuration uses `providers.<id>.models.<model>.variants` as an **array** of
    `{ "id": "...", "settings"?: {...}, "headers"?: {...}, "body"?: {...} }`;
  - a variant's `body` is merged into the outgoing OpenRouter request body; setting
    `body.provider = { only: [tag], allow_fallbacks: false }` pins the endpoint;
  - built-in reasoning variants (`low`, `high`, ...) coexist with custom variants and are not
    affected when custom ids differ;
  - deprecated `provider.*` variants still work in a legacy-only config, but are **ignored**
    when `providers.openrouter.models.<model>` exists (verified: error
    `Variant unavailable for openrouter/test/model: Legacy Venice`). Upstream is therefore not
    reliable on a modern v2 config.
- OpenRouter public API (no key needed):
  - `GET https://openrouter.ai/api/v1/models` -> `{ data: [Model...] }` (472 models at audit time);
  - `GET https://openrouter.ai/api/v1/models/{author}/{slug}/endpoints` -> `{ data: { ..., endpoints: [PublicEndpoint...] } }`;
  - endpoint fields include `tag`, `provider_name`, `pricing` (`prompt`, `completion`, cache
    prices, optional `request`, `discount`, `overrides`), `quantization`, `supported_parameters`,
    `status` (`0` available, negative values not available), `context_length`, `uptime_*`.
  - No per-endpoint data-retention/ZDR field is returned by the public endpoints API, so no
    filter is invented for it.
- OpenCode config discovery: `~/.config/opencode` (or `$XDG_CONFIG_HOME/opencode`), overridden
  by `OPENCODE_CONFIG_DIR`; explicit file via `OPENCODE_CONFIG`; inline `OPENCODE_CONFIG_CONTENT`
  (read-only for us); project `opencode.json(c)` and `.opencode/opencode.json(c)` from cwd to
  filesystem root; system config is read-only for this tool.

## 2. Architecture

- Standard library only (plus `tomli` backport on Python 3.10; `tomllib` otherwise).
- `jsonc.py`: span-preserving JSONC tokenizer/parser (comments, trailing commas, JSON strings)
  with AST node offsets; no regex parsing, no `eval`/`exec`.
- `config.py`: encoding/BOM/newline/indent-preserving config document; surgical text edits:
  updates only the `variants` array of affected OpenRouter models; preserves all other text,
  user variants (raw slices), comments (extracted if displaced), unknown fields.
- `providers.py`: untrusted API data normalization, filtering, sorting, cost calculation (Decimal).
- `api.py`: HTTPS client restricted to `https://openrouter.ai` with redirect host validation,
  TLS verification, timeouts, size limits, retries with exponential backoff + jitter, HTTP 429/5xx
  handling, strict response validation. Never reads or sends API keys.
- `cache.py`: per-resource JSON cache, TTL (default 6 h), atomic writes; stale cache never used
  for deletion without explicit permission.
- `variants.py`: builds variant specs (`id = "Provider: <label>"`, `body.provider`), auto variant.
- `state.py`: per-target ownership state, snapshots of generated variant objects, last target,
  cross-platform file lock (Windows `msvcrt`, POSIX `fcntl`).
- `backup.py`: per-target timestamped backups with SHA-256 metadata, retention (default 10),
  integrity verification, restore.
- `transaction.py`: compare-before-write, atomic temp file + fsync + `os.replace` with Windows
  retries, post-write verification, rollback support.
- `sync.py`: update orchestration (selection, fetch, ownership resolution, dry-run, diff,
  confirmation, backup, atomic write, state update with rollback).
- `discovery.py`, `settings.py`, `scheduler.py`, `logging_utils.py`, `cli.py`.
- CLI entry point: `opencode-provider-sync` (argparse), commands listed in the task.

## 3. Stages

1. Core: errors, paths, jsonc, settings, config, providers, variants, state.
2. Network/cache: api, cache.
3. Reliability: backup, transaction, sync engine.
4. UI: logging/redaction, CLI, discovery, scheduler.
5. Platform: install.ps1/uninstall.ps1, install.sh/uninstall.sh.
6. Tests: unit + CLI/end-to-end with mocked API, mocked scheduler, optional live integration.
7. Docs & finalization: README (EN/RU), UPSTREAM_AUDIT, SECURITY, CHANGELOG, AGENTS, examples,
   CI workflow, build/install check in isolated venv, final audit, git commit (no push).
