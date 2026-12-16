# PROGRESS — opencode-provider-sync

> Working log to resume development after context reset / compaction.

## Current status

- Stage: **8 (v0.2.0 implementation) — completed**.
- Version: `0.2.0` (local working tree changes on top of `8d90036`, no push/tag/release).
- v0.2.0 adds combined provider+reasoning variants (`[reasoning]` disabled/fixed/matrix),
  capability policies, `max_providers`/`max_variants`, `always_include_providers`,
  `[model_overrides]`, `--explain` diagnostics, command-line/status/capture tests and docs
  (`docs/V0.2.0_IMPLEMENTATION_REPORT.md`). Local checks: 327 passed with opt-in integration +
  OpenCode capture, coverage 90%, ruff/mypy/pip-audit/build/wheel install passed.
- Previous release: `0.1.0` (unreleased, local git repository only, no remote/push/publication).
- Local environment verified:
  - Windows 11 x64, Python 3.12.10 (only Python installed locally; CI matrix covers 3.10–3.13),
    git 2.54, OpenCode CLI v2.2.6, PowerShell 5.1 + PowerShell 7, Git Bash (syntax checks only).
- Real user OpenCode configuration, state and scheduled tasks were **not modified**. All
  OpenCode experiments used isolated temporary HOME/XDG directories and a local capture server.
  No scheduled task was installed (`schtasks /Query` only; `status` earlier showed not installed).

## Completed stages

### Stage 1 — Research
- [x] Cloned upstream to `%TEMP%\opencode-upstream-audit`; studied all files, 2 commits, MIT license.
- [x] Audited OpenCode 2.2.6 docs, `https://opencode.ai/config.json` schema and runtime behavior.
- [x] Verified v2 `providers.<id>.models.<id>.variants` array + `body` works end-to-end (local
      capture server received `provider: {only, allow_fallbacks}`); reasoning variant `#high`
      coexists; legacy `provider.*` variants are ignored when v2 `providers.openrouter.models`
      exists.
- [x] Audited live OpenRouter API + OpenAPI schema; discovered `-1` router pricing sentinel,
      empty endpoints for routers/batch/aliases, and `status` enum (`0` available, negative not).
- [x] `docs/UPSTREAM_AUDIT.md`, `IMPLEMENTATION_PLAN.md` written; local `git init`.

### Stage 2 — Core
- [x] `errors.py`, `paths.py`, `jsonc.py` (span-preserving JSONC parser/AST), `settings.py`
      (TOML + validation), `config.py` (structure validation, surgical variant edits preserving
      comments/format/BOM/CRLF/indent), `providers.py` (filters/sort/cost), `variants.py`
      (`Provider: ` ids, Auto variant), `state.py` (ownership/last target/file lock).
- [x] `cache.py` (TTL cache, atomic) and `api.py` (official HTTPS endpoints only, redirect/TLS/
      size/timeout checks, strict normalization, retries/backoff/429/5xx, offline/stale rules).

### Stage 3 — Reliability
- [x] `transaction.py` (snapshot/conflict check/temp+fsync+replace with Windows retries/verify),
      `backup.py` (timestamped copies, SHA-256 manifest, state snapshot, dedupe, prune, restore
      verification), `sync.py` (update engine, ownership, dry-run, redacted diff, confirmation,
      backup, atomic write, state rollback).

### Stage 4 — UI
- [x] `logging_utils.py` (secret redaction), `discovery.py` (OpenCode locations/env vars, no silent
      choice among multiple candidates), `cli.py` (all required commands/options, exit codes),
      `settings.py` + `examples/config.toml`.

### Stage 5 — Windows / platform integration
- [x] `scripts/install.ps1` (tested on real PowerShell 5.1 with temp `LOCALAPPDATA`, `-NoPath
      -NoSchedule`, Cyrillic paths: venv + package + wrapper created; no real PATH/schedule/config
      changes), `scripts/uninstall.ps1` (syntax check; not executed to avoid touching Task Scheduler).
- [x] `scripts/install.sh`, `scripts/uninstall.sh` (Git Bash `bash -n` syntax check; not executed
      on Linux/macOS).
- [x] `scheduler.py` (Windows schtasks, Linux crontab, macOS launchd; mocked tests only).

### Stage 6 — Testing / CI
- [x] 225 unit/CLI tests + 1 opt-in integration test (226 with integration enabled). All pass
      locally on Windows 11 / Python 3.12. Covers all mandatory scenarios from the task.
- [x] Live public-API integration test passed (`OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION=1`).
- [x] Live smoke: isolated CLI `update --dry-run --diff`, `update --yes`, second run idempotent,
      `validate`, `status` on real API (`meta/muse-ember-1.1:free`); generated config accepted by
      OpenCode 2.2.6 `--standalone debug config` with all variants visible.
- [x] `.github/workflows/ci.yml` (YAML parsed with PyYAML): test matrix Windows/Linux/macOS ×
      Python 3.10–3.13, ruff format/check, mypy, pytest; build+isolated wheel CLI check; optional
      integration on workflow_dispatch; pip-audit on Python 3.10 runtime dependency.
- [x] `ruff check`, `ruff format --check`, `mypy src` pass.
- [x] Package built (`python -m build`: sdist + wheel) and wheel installed in fresh venv; CLI
      `--version`/`--help` work.

### Stage 8 — v0.2.0 implementation
- [x] Researched OpenCode 2.2.6 variant mechanism (`packages/core/src/variant.ts`,
  `model-resolver.ts`, `config/plugin/provider.ts`) and OpenRouter reasoning/provider routing docs.
- [x] Capture-tested real OpenCode CLI 2.2.6 with a local server: `settings.reasoning` + `body.provider`
  sends `model`, `provider.only/allow_fallbacks`, `reasoning.effort` together; Auto sends
  `provider.sort/require_parameters`; built-in `max` and user `high` variants coexist.
- [x] Implemented reasoning modes/capability policies, limits, favorites, overrides, CLI explain/status
  diagnostics, opt-in capture test and expanded unit/regression tests; updated EN/RU docs/examples.
- [x] Local checks: `pytest -q` 324 passed / 3 skipped; with opt-in integration + capture 327 passed;
  coverage 90% (4571 statements, 456 missed); ruff format/check, mypy, pip-audit, build and isolated
  wheel CLI check passed. CI not run remotely (no push).

### Stage 7 — Documentation / finalization
- [x] `README.md` (EN), `README.ru.md` (RU), `docs/UPSTREAM_AUDIT.md`, `SECURITY.md`,
      `CHANGELOG.md`, `AGENTS.md`, `examples/config.toml`, `examples/opencode.before.jsonc`,
      `examples/opencode.after.jsonc`, `MANIFEST.in`, `.gitignore`, `LICENSE` (upstream MIT + fork).
- [x] Final local git commit prepared (no push/publication).

## Key decisions

- Current OpenCode v2 format only (`providers.openrouter.models.<model>.variants` array with
  `body`); legacy `provider.*` blocks are detected/warned and left untouched.
- Managed variant ids start with `Provider: ` to avoid built-in reasoning variant collisions.
- Ownership in separate per-target state file with exact snapshot; missing/corrupt state means
  user-owned. Modified owned variants are released to user ownership, never overwritten.
- Span-preserving custom JSONC parser/editor; no regex parsing; no third-party runtime deps on
  Python 3.11+ (`tomli` only on 3.10).
- Empty endpoints response is a non-fatal "no endpoints advertised" skip (router/batch/alias
  models); malformed/partial/network errors are failures that keep existing variants; HTTP 404 is
  the only authoritative removal signal.
- Backups store config bytes + SHA-256 + ownership-state snapshot; identical config bytes never
  create a duplicate copy (manifest state refreshed if needed); restore restores/deletes state
  according to snapshot.
- Cost = effective price (discount applied) × configured tokens + optional per-request price;
  no invented data-retention filter (not in public API).

## Residual notes / known limitations

- Local Python is only 3.12; Python 3.10/3.11/3.13 and Linux/macOS are covered by CI configuration
  but were not executed in this Windows environment (CI run requires pushing/enabling Actions,
  which was not requested).
- `scripts/uninstall.ps1` / `.sh` were syntax-checked but not executed (to avoid real Task
  Scheduler/cron/launchd changes during development); installation path was verified with
  `install.ps1 -NoPath -NoSchedule`.
- Real `install-schedule` was never executed (only `--dry-run` and mocked scheduler tests /
  read-only `status` query).
- Data-retention/ZDR policy filter not available in public endpoints API.
- Caching/reasoning tokens/long-context overrides not included in estimated cost.
