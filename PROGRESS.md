# PROGRESS — opencode-provider-sync

> Working log to resume development after context reset / compaction.

## Current status

- Stage: **9 (pre-release scheduler hardening and release preparation) — completed**.
- GUI 0.3.0 implementation in progress: S01–S13 and control-point A tasks R1–R6 completed, S14
  implemented and awaiting independent verification per
  `docs/GUI_PROGRESS.md`
  (CLI contracts/isolation, ownership validation plus safe rollback/retry checks, ownership-gated
  safe diff/preview/output redaction, metadata
  reliability/generation completion, safe AST-projected diff/output with log path collision
  protection, shared read services/client configuration with metadata refresh and cache
  token pricing, read-only update plan preparation with fingerprints/decisions/issues,
  protected pair commit with crash-recovery marker, backup verification and GUI `apply_update`,
  manual backup/restore services with manifest/version checks, deferred retention, safe
  diff previews, legacy-state handling and confirmed recovery completion, verified
  snapshot-bound backups with safe pair restore, separate state deduplication, guarded cleanup
  and explicit legacy ownership reset, and quantization bit-width filters with TOML global/model
  overrides and CLI flags in core plus `update`/`list-providers`, safe exclusion diagnostics,
  old-cache/TOML compatibility and V2 protection when quantization metadata is missing, exact
  endpoint tag allow/deny lists with global/model/CLI precedence, repeatable CLI flags, visible
  conflict/missing-tag diagnostics including empty responses, unchanged provider patterns and
  V2/user-variant guarantees, optional lazy GUI entry point with `gui`/`gui-test` extras,
  clear missing-extra diagnostics, six-page Qt shell, single Session, ru/en startup `tr`
  catalogues and offscreen no-write/no-stderr checks, one-worker QThread background jobs with
  queued progress/completed/failed/finished signals, progress/status/cancel widgets, thread-safe
  Event cancellation with interruptible retry backoff, bounded endpoint-fetch futures window,
  non-cancellable commit boundary and deferred non-blocking window close, read-only overview page
  with safe first-show target discovery, unique-target auto selection, mandatory explicit choice for
  multiple targets (including saved), manual OpenCode/TOML path selection through `cli_config`,
  system/inline exclusion, JSONC/TOML/config/legacy/v2/ownership/cache/schedule display, localized
  source labels and background check progress/cancel/stale-generation protection without any file
  writes; BF1 fixes (B1) merge repeated endpoint-tag
  CLI flags across root and
  subcommand positions and (B2) expose structured `min_providers_not_met` shortfall diagnostics in
  preview decisions/issues and CLI output without changing selection or V2 safety; F1
  (A32 D1/D6) keeps the last restorable copy under
  `keep=1`, marks emergency copies non-restorable and makes recovery instructions executable;
  F2 (A32 D2/D4/D5) rejects impossible manual ownership, hides unverified preview ids and manifest
  reasons; F3 (A32 D3/D7) protects the settings TOML path from service-file collisions and reports
  last-target save failures as safe warnings on applied results; S14 shared format-preserving TOML
  draft and exact V1 unknown-setting diagnostics implemented and awaiting independent verification).
- Version: `0.2.0` (target public release; release commit is pushed and published as `v0.2.0`;
  see `docs/V0.2.0_RELEASE_REPORT.md` for actual publication results).
- v0.2.0 adds combined provider+reasoning variants (`[reasoning]` disabled/fixed/matrix),
  capability policies, `max_providers`/`max_variants`, `always_include_providers`,
  `[model_overrides]`, `--explain` diagnostics, persistent rotating scheduled-update log,
  hardened Windows Task Scheduler integration, command-line/status/capture tests and docs
  (`docs/V0.2.0_IMPLEMENTATION_REPORT.md`, `docs/V0.2.0_SCHEDULER_HARDENING_REPORT.md`).
- Manual smoke tests completed successfully: backup/restore, reasoning effort benchmark,
  initial scheduler test, and final scheduler hardening protocol (20/20 checks,
  `docs/tests/2026-12-16-windows-scheduler-hardening.md`).
- Previous release: `0.1.0` (local history only, never published).
- Local environment verified:
  - Windows 11 x64, Python 3.12.10 (only Python installed locally; CI matrix covers 3.10–3.13),
    git 2.54, OpenCode CLI v2.2.6, PowerShell 5.1 + PowerShell 7, Git Bash (syntax checks only).
- Release preparation tests use isolated temporary homes and mocked system calls; the owner's
  working OpenCode configuration and scheduled task were inspected before and after manual smoke
  testing and remained valid with the same SHA-256.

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

### Stage 9 - Pre-release scheduler hardening
- [x] Fixed D1: Windows scheduler status/install/uninstall no longer parses localized
      `schtasks.exe` text; uses static PowerShell 5.1 ScheduledTasks scripts with structured
      results, error categories/HRESULTs, safe OEM/UTF output decoding and no command injection.
- [x] Added E1: persistent rotating `scheduled-update.log` (default 1 MiB, 3 archives) written by
      non-dry-run updates including `--quiet`, with timestamps, version, result, exit code,
      duration, counters, no-changes/cache/warnings/errors, redaction; `status` shows path and
      last result.
- [x] Added E2-E5 task defaults: StartWhenAvailable=true, WakeToRun=false, battery start/finish
      enabled, MultipleInstances=IgnoreNew, ExecutionTimeLimit=PT15M, RestartCount=3,
      RestartInterval=PT5M; existing task re-registration is idempotent.
- [x] Added regression tests for localized/access-denied/error status, safe arguments, idempotent
      install/uninstall, dry-run side effects, log creation/rotation/redaction/quiet, exit codes,
      stale lock/temp recovery and Linux/macOS scheduling; updated EN/RU docs/security/examples.
- [x] Full verification and report: `docs/V0.2.0_SCHEDULER_HARDENING_REPORT.md`.
- [x] Final manual Windows smoke test (20/20 checks): D1 fixed, E1/E2 exercised, E3–E5 confirmed
      in real Task Scheduler, missed-run recovery and dry-run verified; recorded in
      `docs/tests/2026-12-16-windows-scheduler-hardening.md`.

### GUI 0.3.0 - S14 shared TOML draft and format preservation
- [x] Added Qt-free `gui/draft.py` with one shared `SettingsDraft` (`path`, `original_snapshot`,
  `bom`, `newline`, `original_text`, `text`, `document`, `settings`, `issues`, `dirty`, `revision`)
  and `open_draft`/`edit_text`/`edit_value`/`validate_draft`; no disk writes, `None` deletes only
  the local key, no-op preserves bytes/AST/revision, invalid/broken buffers remain editable but are
  never patched by the form, and semantic validation delegates to `settings.parse_settings_bytes`.
  `edit_value` mutates real TOMLKit document nodes/containers only, with no custom parser, scanner
  or fallback; missing TOMLKit keeps text intact with diagnostic `tomlkit_unavailable` and blocks
  patches.
- [x] Preserved comments/trivia, ordering, inline/dotted forms, quote style, array element layout
  and comments, exact numeric text, BOM/CRLF/mixed endings and final newline; parser disagreement
  between TOMLKit and tomllib/tomli blocks the document. Added `UnknownSettingError` with
  `unknown_setting` code and exact tuple path segments from `_check_unknown`, rendered with
  `format_toml_path` while keeping existing CLI messages; `Session.draft` added in `window.py`.
- [x] Tests: expanded `tests/gui/test_draft.py` to 28 tests covering T1–T2, format preservation,
  dotted alias IDs, arrays, unknown root/filter/override fields, broken text, parser mismatch,
  missing TOMLKit without fallback and a TOMLKit AST mutation proof for `edit_value`.
- [x] Checks (18.12.2026, provided GUI venv, `PYTHONPATH` only current `src`, UTF-8, Qt
  offscreen): targeted
  `python -m pytest -q -p no:cacheprovider tests/gui/test_draft.py tests/test_cli_contracts.py tests/test_settings.py tests/test_overrides.py`
  — **129 passed** (all 28 `test_draft.py` tests ran with TOMLKit 0.15.3, no skips). `ruff check
  --no-cache src tests` and `ruff format --check --no-cache src tests` — passed (77 files
  formatted). `mypy --cache-dir <temp> src` — 30 source files, 0 issues; separate GUI check —
  7 files, 0 issues. K with absolute `tests/gui` ignore — **960 passed, 2 failed, 3 deselected**;
  G including 74 GUI tests — **1034 passed, 2 failed, 3 deselected**. Both failures are
  environment-only (`test_isolation.py::test_environment_is_cleared_before_import_in_child`,
  package absent in child with test-only `PYTHONPATH`, and `test_scripts.py::test_shell_installers_syntax`,
  Git Bash sandbox `NtCreateDirectoryObject 0xC0000022`). `python -m compileall -q src tests` and
  CLI `--version` (`0.2.0`) passed. Second acceptance correction fixed inline-table separator
  trivia on insertion/deletion, comment-delayed array comma normalization, Ruff I001/E402/UP012
  and formatting in `draft.py`/`test_draft.py`. Build/B was not run because S14 requires K+G and
  would create out-of-scope artifacts; Git checks skipped because Git is absent. Version remains
  0.2.0; S14 awaits independent acceptance. See `docs/GUI_PROGRESS.md` for commands and residual
  TOMLKit-internal trivia risks.
- [x] Third targeted S14 correction (18.12.2026, explicitly authorized): per-import
  `# type: ignore[import-not-found, unused-ignore]` annotations on optional `tomlkit.container` and
  `tomlkit.items` imports in `gui/draft.py` keep CLI `mypy src` green without the GUI extra and both
  GUI mypy runs green against real TOMLKit; no runtime dependency, global `ignore_missing_imports`,
  `pyproject.toml`, AST, validator, or test changes. Re-ran targeted draft/CLI/settings/overrides
  tests (129 passed), Ruff check/format (77 files), K mypy (30 files), G mypy `src` (30 files) and
  separate `gui` (7 files). Sandbox full runs K 960 passed / G 1034 passed, 3 deselected each, with
  the same two sandbox-only `test_isolation`/`test_scripts` failures; independent host run remains
  K 962 passed / G 1036 passed. S14 remains awaiting independent acceptance.

### GUI 0.3.0 - S11 optional entry point and Qt shell
- [x] Added optional `gui` (`PySide6`, `tomlkit`) and `gui-test` (`pytest-qt`) extras, kept CLI
  dependencies unchanged (tomli only on Python 3.10), and declared the separate
  `opencode-provider-sync-gui = "opencode_provider_sync.gui_entry:main"` GUI script. Lazy
  `gui_entry.main() -> int` imports `tomlkit`/Qt only when started, prints install instructions and
  returns non-zero when PySide6/TOMLKit is missing, uses a Windows native message when stderr is
  absent, and does not mask unrelated import errors.
- [x] Added `gui/window.py` shell: `QMainWindow` with six-item `QListWidget` navigation, six-page
  `QStackedWidget`, common target/status/progress/cancel row with future actions hidden, one
  per-window `Session`, and `gui/i18n.py` built-in Russian/English `tr(key, **params)` catalogues
  with matching placeholders. `gui/app.py` bootstraps `QApplication`/`MainWindow` without creating
  preferences or user files; first launch and close perform no network, scheduler or sync work.
- [x] Tests: new `tests/test_gui_entry.py`, `tests/gui/conftest.py`,
  `tests/gui/test_gui_shell.py` cover lazy CLI isolation, missing-extra diagnostics including
  stderr-less Windows, unmasked import errors, six-page navigation in ru/en, hidden unavailable
  actions, independent sessions, offscreen create/show/close and real entry-point subprocess with
  zero profile file changes and empty stderr. CI adds a GUI matrix (3 OS on 3.12, Windows on
  3.10/3.13) running offscreen pytest-qt, full CLI+GUI mypy checks and GUI dependency audit while
  keeping the Qt-free CLI matrix. Docs updated; version remains 0.2.0.
- [x] Checks: K (no Qt, separate `.venv`) — 949 passed, 3 deselected; G (separate venv with GUI
  extras) — 957 passed, 3 deselected; targeted
  `python -m pytest -q tests/test_gui_entry.py tests/gui/test_gui_shell.py` — 21 passed;
  ruff format/check clean; mypy `src` (27 files) and
  `src/opencode_provider_sync/gui` (4 files) clean; `opencode-provider-sync --version` 0.2.0.
  See `docs/GUI_PROGRESS.md` for details.

### GUI 0.3.0 - S05 services and client configuration
- [x] Added `services.py` DTOs and functions (`inspect_target`, `configured_models`,
  `effective_settings`, `make_client`, `catalog`, `inspect_providers`), wired CLI/update to the
  shared client factory and unified override order; aliases reuse one endpoint fetch per API ID.
- [x] Added `update --refresh` with TTL bypass, validated cache/time update only on success,
  preserved snapshot on failure and offline rejection; added `cost.cache_read_percent` /
  `cost.cache_write_percent`, Decimal cache-aware request cost, `cache_read`/`cache_write` sorts,
  `list-providers --cache-prices`, extended JSON fields, explain reasons and docs/examples.
- [x] Tests: new `tests/test_services.py` and `tests/test_cache_cost.py` (P01–P02, K03–K06);
  targeted suite 140 passed; full K suite green (see `docs/GUI_PROGRESS.md`).

### GUI 0.3.0 - S06 read-only update planning
- [x] Extracted `parse_settings_bytes`, added `prepare_update`/`PreparedUpdate`/`Preview`/
  `ModelDelta`/`VariantDecision`/`Progress`/`FileVersion` DTOs, plan identity fingerprints,
  issue accumulation (including logger-only warnings), refresh-aware planning, V2 price-loss
  protection and one shared planning path for dry-run and apply (`run_update` output preserved).
- [x] Tests: new `tests/test_update_plan.py` (17 tests covering T5, E7–E8 core, parity,
  state-only, 404, partial failure, reorder, alias mismatch, changed inputs, P03 and K07);
  targeted suite 93 passed; full K suite 504 passed / 3 deselected (see `docs/GUI_PROGRESS.md`).

### GUI 0.3.0 - S07 confirmed plan commit
- [x] Added `recovery.py` with `commit_pair`/`CommitResult`, private recovery marker and
  `check_recovery`; verified backups, protected config/state pair writes, bounded rollback that
  preserves external edits, unknown-schema state refusal and structured stale/failed/
  recovery_required statuses.
- [x] Added GUI `apply_update` (confirmation id, read-only re-prepare, plan fingerprint compare,
  single target lock, under-lock version/recovery check, partial status) and routed CLI
  `run_update` through the same internal commit without a second GET; added structured
  `UpdateResult.status` and state preparation/validation helpers; `atomic_write_bytes` now runs
  `before_replace` before every replace attempt.
- [x] Tests: new `tests/test_update_commit.py` (19 tests covering E7 recheck, cache TTL, P03–P04,
  K07, state-only, ENOSPC/post-replace failure, crash markers, backup verification, unknown state,
  cancellation, cross-process lock and direct commit); targeted suite 68 passed; full K suite
  523 passed / 3 deselected (see `docs/GUI_PROGRESS.md`).

### GUI 0.3.0 - Control point A · R1 ownership and alias protection
- [x] Update planning now builds config and ownership-state state from the measured snapshot bytes
  (missing targets use an in-memory empty document) instead of re-reading files.
- [x] One strict state parser is shared by live loading, overwrite checks and backup validation:
  rejects duplicate JSON keys, non-finite constants, relative/foreign targets, invalid model/API
  fields and malformed pinned/Auto/reasoning specs; pinned tags must match the single provider pin.
  Untrusted state is never overwritten and invalid records never confer ownership.
- [x] Alias key conflicts from CLI/TOML `--add-missing` or model selector references are refused
  before any GET or write; selector references no longer replace configured v2 mappings.
- [x] Tests: added regression coverage in `test_state.py`, `test_sync.py`, `test_services.py`,
  `test_write_races.py`; targeted suite 72 passed and related state/recovery/metadata/reasoning
  suites 101 passed (no full K run in R1; it is deferred to A32).

### GUI 0.3.0 - Control point A · R3 untrusted OpenRouter responses and cache
- [x] HTTP 404 is converted to model absence only when the failing URL exactly matches the requested
  resource; foreign/redirected 404s remain API errors and preserve variants and ownership state.
- [x] Invalid/contradictory `Content-Length` and duplicate JSON keys are rejected for network
  responses and cache reads; missing `Content-Length` is still accepted. Normalized cache entries
  strictly validate IDs, types and significant fields before use, and legacy entries without
  completeness markers flag ambiguous supported parameters, context, quantization and reasoning.
- [x] Stale catalog fallback after a network error protects dependent `--free-only` models in
  addition to reasoning models, preserving variants/state while explicit offline stale snapshots
  and independent model updates keep working; confirmed exact 404 removal is unchanged.
- [x] Tests: new regression coverage in `test_api.py`, `test_metadata_safety.py` (and shared
  `conftest.py` 404 URL fixture); targeted `test_api.py`/`test_metadata_safety.py` 126 passed;
  combined related API/plan/sync/services/commit/reasoning/CLI/recovery suites 422 passed (no full
  K run in R3; it is deferred to A32).

### GUI 0.3.0 - Control point A · R4 confirmed settings and post-backup recheck
- [x] Update planning resolves settings from the verified TOML snapshot and rejects a contradictory
  `Settings` object before lock/plan/write; the confirmed snapshot is carried in `PreparedUpdate`
  and used for planning, locking, backups/retention and commit. CLI `--lock-timeout` is an explicit
  allowed override; no-TOML and `update --yes` single-GET behavior are preserved.
- [x] Read-only preview redirects client/cache/fallback/retry logging into local `Issue`s without
  touching cache files or connected log handlers, and validates injected client
  offline/refresh/no-cache policy without allowing it to weaken the requested request policy.
- [x] `commit_pair` re-verifies TOML/configuration/ownership-state versions after backup creation
  and immediately before the first write (including order-only reorders), and restore uses the
  same settings-version check.
- [x] Tests: new regression coverage in `test_update_plan.py`, `test_update_commit.py` and
  `test_cli.py`; targeted suite 78 passed; combined related suites 493 passed (no full K run in R4;
  it is deferred to A32).

### GUI 0.3.0 - Control point A · R5 protected files and truthful result
- [x] Target paths are validated before writes or scheduled-log rotation against the settings file,
  config/state, last-target, target lock, recovery marker, configured log and scheduled-update log
  including numeric rotation slots; collisions use normalization, real paths and `samefile` and are
  rejected in CLI loading and update/restore/commit entry points. Scheduled-log writes also validate
  rotation slots before rotating.
- [x] `commit_pair` tracks whether the config replacement was never started, confirmed or unknown,
  and only rolls back after a confirmed own replacement with both config and state re-checked
  against the expected new/old pair before every rollback attempt. Unknown outcomes, external
  expected-byte writes and external new targets preserve files and the marker; a created target
  without a verified backup copy is preserved with the marker and returns `recovery_required`.
- [x] Post-commit progress/notification exceptions become warning issues without changing an
  applied result; post-commit prune/scheduled-log maintenance failures preserve the applied result;
  pre-commit cancellation and failures retain `cancelled`/failure behavior, and no-change
  `apply_update` with model failures keeps exit code 1.
- [x] Tests: regression coverage added in `test_security.py`, `test_write_races.py`,
  `test_update_commit.py`, `test_recovery.py` and updated `test_sync.py`; targeted suite 72 passed
  and related suites 510 passed (no full K run in R5; it is deferred to A32). Full emergency-recovery
  protocol is excluded from the current plan (not part of R6).

### GUI 0.3.0 - Control point A · R6 verifiable backups and safe pair restore
- [x] Backup verification binds one strict manifest snapshot to the actual files: schema type,
  target, state-presence flag, config and ownership-state sizes/hashes, and rejects malformed
  schema/flag/metadata or a manifest target changed after creation. Copy creation re-checks both
  working files before publishing, and `commit_pair` re-verifies the backup manifest and pair
  immediately before writing.
- [x] Deduplication requires an identical verified configuration/state pair. Same configuration
  with a different state creates a separate copy; automatic and manual copies never mutate an
  earlier manual manifest (historical in-place state refresh only on explicit low-level
  `refresh_duplicate_state=True`).
- [x] Retention deletes only verified own copies for the target, re-verifies immediately before
  unlink, preserves foreign/invalid-manifest files, defers cleanup until operation success and
  `keep=1` preserves the last working copy when a new copy is corrupt or a write fails. Pending
  recovery markers forbid automatic cleanup and mixed-pair manual backups.
- [x] Restore requires both configuration and ownership state to match expected results; matching
  JSONC alone no longer succeeds when state differs (missing state is restored, with a pre-restore
  safety backup). Legacy manifests without a trustworthy `state_present` flag explicitly reset
  ownership on document replacement, preserve the original config/state pair in the safety backup,
  stop before writing if current state cannot be safely reset, and leave a normal no-op when the
  configuration already matches. Recovery markers remain on unconfirmed/mixed results and the
  message references only the existing `restore` command.
- [x] Tests: regression coverage added/updated in `test_transaction_backup.py`,
  `test_recovery.py` and `test_update_commit.py`; red run 16 failed / 62 passed, green targeted
  four-file suite 112 passed, related suites 414 passed, ruff format/check and mypy clean (no full
  K run in R6; it is deferred to A32). `cli.py` and `state.py` needed no code changes.
  Full emergency-recovery protocol remains excluded from the current plan.

### GUI 0.3.0 - Control point A · F1 restorable retention and recovery guidance
- [x] Both A32 D1 scenarios reproduced before changes in an isolated profile: with `keep=1` a
  backup of broken JSONC removed the only restorable copy, and restoring a valid copy over broken
  JSONC removed the selected backup while leaving only the non-restorable pre-restore safety copy.
- [x] `backup.py`/`recovery.py`: one shared strict snapshot suitability check (manifest, target,
  state metadata/validation and strict OpenCode JSONC parsing via `parse_restorable_config`) is
  used by restore preparation/re-verification, listing and retention. Emergency copies of broken
  documents remain on disk, are reported as non-restorable in copy listings/create warnings, do
  not count toward `keep` and cannot evict the last restorable copy; normal pruning of multiple
  valid copies, deduplication, legacy manifests, manual-copy protection and foreign-file
  protection remain intact.
- [x] `recovery.py`/`cli.py`/`sync.py`: recovery and backup-block guidance now lists `restore
  --list`, explicit restore by verified backup name with the same `--config`/`--settings`, and
  manual inspection/block status when no restorable backup exists; unverified marker names are
  not shown. `restore --latest` reports an unsuitable newest copy and suggests explicit selection,
  never silently restoring an unverified copy; `restore`/`backup` warnings and copy rows expose
  non-restorable snapshots.
- [x] Tests: added F1 regressions in `test_transaction_backup.py`, `test_recovery.py`,
  `test_cli.py` and extended recovery-message assertions in `test_update_commit.py`; targeted
  five-file suite 154 passed; ruff format/check and mypy clean; no full K run (deferred to the
  next A32 re-check), S09 not started.
- [x] Residual risk: non-restorable emergency copies are intentionally preserved and could
  accumulate until removed manually; `restore --latest` still selects only the newest copy rather
  than automatically choosing an older restorable one.

### GUI 0.3.0 - Control point A · F2 false ownership, preview ids and manifest reasons
- [x] Both A32 D2 scenarios reproduced before changes in an isolated profile: a manual variant with
  an impossible `manual` id and a pin-shaped body (with or without `allow_fallbacks`) was accepted
  as owned and would be removed/replaced on update. D4 and D5 scenarios reproduced too: an
  arbitrary manual id appeared in public preview decisions/repr, and a tampered manifest reason
  appeared in `CopyRow` and `backup`/`restore --list` stdout.
- [x] `state.py`: one shared strict validator for live and backup state (`validate_state_bytes` /
  `validate_backup_state_bytes` / `StateStore.load_bytes`) now requires the mandatory `Provider: `
  prefix and a label derivable from the stored provider name/tag by the generator (base label,
  duplicate-name tag suffix, numeric conflict suffix, long-name normalization compatible with
  v0.2.0), a non-empty provider name, one pin equal to the tag, mandatory boolean
  `allow_fallbacks`, reasoning effort/settings/`require_parameters` consistency, and exact Auto
  shapes. Impossible ids/structure (for example `manual` with a pin body) grant no ownership and
  do not rewrite untrusted state.
- [x] `sync.py`: public `VariantDecision` entries for unowned variants use `variant_id=None`;
  modified/duplicate conflict messages no longer quote unverified variant ids. Internal plans and
  configuration keep the original user variant unchanged; managed decisions stay informative.
- [x] `recovery.py`: `list_copies`/`CopyRow` exposes manifest reasons only for verified tool values
  (`manual`, `pre-update`, `pre-restore`), using neutral `unknown`/`unverified` placeholders for
  unknown reasons or unverified manifests without modifying stored copies or manifests. CLI
  `backup --list`/`restore --list` inherit the safe values; F1 diagnostics for unsuitable copies
  remain.
- [x] Positive compatibility tests generated real specs with the current generator (ordinary pins,
  `allow_fallbacks` true/false, Auto, reasoning fixed/matrix, duplicate display names, long names
  with normalization, numeric conflict suffix); the actual v0.2.0 `variants.py` from `git show`
  produced states also passed both validators (checked separately in an isolated temp directory).
- [x] Tests: added F2 regressions in `test_state.py`, `test_sync.py`, `test_update_plan.py`,
  `test_recovery.py`, `test_cli.py` and `test_safe_output.py`; updated existing ownership fixtures
  to generator-realistic shapes. Targeted/adjacent runs: 371 passed (state/sync/services/write
  races/update plan/commit/recovery/backup/safe output/CLI/reasoning/metadata/contracts/scheduled
  log/redaction/security) and 255 passed (api/cache/config/examples/jsonc/limits/overrides/
  providers/settings/isolation); ruff format/check and mypy clean; no full K run (deferred to the
  next A32 re-check), S09 not started.
- [x] Residual risk: a state record forged to exactly match a generator-plausible id, provider
  name, tag and body is structurally indistinguishable and still grants ownership; manifest reason
  display is limited to the three known tool values, while unknown future values show a neutral
  placeholder without changing the manifest.

### GUI 0.3.0 - Control point A · F3 TOML path protection and last-target warning
- [x] Both A32 D3 scenarios reproduced before changes in an isolated profile: TOML settings stored
  at `last_target_file` were replaced by JSON after update (exit 0), and empty valid TOML at the
  target lock path became one NUL byte on Windows (exit 1). Both D7 scenarios (`StateError` and
  `OSError` while saving `last_target` after a confirmed apply) produced `applied` with no warning
  in `CommitResult`/`UpdateResult` or CLI output; new regressions were 31 failed, 3 passed before
  changes.
- [x] `logging_utils.py`/`cli.py`: `validate_target_path` checks both the configuration target and
  the actual settings TOML path (standard or `--settings`) against the target configuration,
  ownership state, last-target, target/backup lock files, recovery marker, configured log and
  scheduled-update log/rotation slots before logging setup, rotation, lock acquisition or service
  writes; existing normalization/realpath/`samefile`/`_paths_collide` and R5 protection are used.
- [x] `state.py`/`recovery.py`/`sync.py`: `LastTargetStore.save` propagates failures, `_update_last_target`
  compares normalized targets and returns a safe `last_target_failed` warning instead of swallowing
  errors, `commit_pair` reports it in `CommitResult.issues` while keeping `applied`/exit 0, and
  `run_update` propagates post-commit warnings to `UpdateResult.warnings`, lines and CLI output;
  restore CLI emits the same warning through `_print_restore_issues`.
- [x] Tests: added `tests/test_f3_guards.py` (34 tests) covering both A32 D3 scenarios, both roles
  for all protected paths, Windows case/relative/equivalent/hardlink/symlink paths, CLI
  update/backup/restore and programmatic update/prepare/commit/restore entry points, no writes before
  refusal, positive custom TOML and no-TOML flows, and D7 StateError/OSError for update/restore plus
  already-saved target and secret redaction. Targeted/adjacent runs: 216 passed and 159 passed;
  ruff format/check, mypy and `git diff --check` clean; no full K run (deferred to A32 re-check), S09
  not started.
- [x] Residual risk: path-check-to-syscall race remains in R5 scope; a programmatic `create_copy`
  called only with a `Settings` object and no settings file path cannot validate an unknown path;
  ordinary CLI failure logs for unrelated scheduled log paths follow existing policy, while a
  conflicting journal/lock is never opened.

### GUI 0.3.0 - Control point A · F2.1 case-insensitive reserved Auto ownership
- [x] Reproduced the remaining A32 D2 scenario on revision `4ff82e4`: a manual variant with id
  `Provider: auto (openrouter)` (and other casing variants, with and without reasoning) and a
  matching pin-shaped state passed both validators, and update applied (+3/-1, manual removed)
  instead of rejecting the state; 10 new regression cases failed before the fix.
- [x] `state.py`: `_pinned_label_is_valid` compares the unsuffixed pinned base label against the
  reserved Auto label case-insensitively (`casefold()`), matching `variants.py`. The fix applies to
  live and backup validation; suffixed generator conflict labels such as `auto (openrouter)
  (mine/pin)` (also with reasoning) remain valid, as do canonical Auto and Auto reasoning ids.
- [x] Tests: added case-insensitive Auto rejection (pinned and Auto-id forms, with/without
  reasoning), real `build_variant_specs` positive checks for lowercase/mixed Auto-like provider
  names, duplicate-name and reasoning conflict suffixes, and an update-level regression preserving
  the manual variant and exact config/state bytes with `StateError`. v0.2.0 output test remains
  green.
- [x] Checks: targeted state/sync/update-commit/write-races plus D2 CLI regression — 111 passed;
  ruff format/check, mypy and `git diff --check` clean; no full K run, no S09, commit/push not done.

### GUI 0.3.0 - Control point A · F4 targeted A32.2 blocking findings
- [x] Reproduced all four A32.2 blocking scenarios before changes in isolated tests: composite
  `auto (openrouter)` / `Auto (OpenRouter)` pin labels with and without reasoning passed both state
  validators and an update replaced the manual variant; version-only settings paths at `last_target`
  and target lock passed `prepare_update`/`run_update`/`apply_update` and direct `commit_pair`;
  untrusted-state errors quoted the synthetic manual variant id in issues, stderr and
  `scheduled-update.log`; recovery guidance promised restore when a verified copy existed but the
  current ownership state was untrusted. New regressions: 18 failed, 2 positive Auto-conflict cases
  passed before the fix.
- [x] `state.py`: `_pinned_label_is_valid` rejects the full pinned label (after confirmed reasoning
  suffix removal) when it case-insensitively equals the reserved Auto label, preserving canonical
  Auto/reasoning, generator conflict suffixes (` 2`), v0.2.0 output and `build_variant_specs`
  compatibility; untrusted-state validation no longer quotes the untrusted variant id.
- [x] `sync.py`/`recovery.py`: one helper derives the effective settings path from a real
  `FileVersion.normalized_path` when no explicit `settings_path` is supplied (synthetic
  `<arguments>` remains pathless) and applies it in `prepare_update`, `run_update`, `apply_update`,
  `commit_pair` and restore path validation before GET, lock, logging or writes.
- [x] `recovery.py`: recovery/backup/restore guidance and preparation now account for whether the
  current untrusted state would have to be replaced/removed; such restores are refused at
  preparation with `restore --list` + manual inspection guidance and no restore promise, while
  valid-state F1 restore flows remain unchanged and damaged state/marker/copies are never modified.
- [x] Tests: new B1-B4 regressions plus targeted/adjacent suites passed; ruff format/check, mypy and
  `git diff --check` clean; no full K run (deferred to independent re-check), S09 not started,
  commit/push not performed.
- [x] Residual risk: structural forged state matching generator output remains indistinguishable;
  path-check-to-syscall races remain in R5 scope; legacy no-marker untrusted-state deletion still
  refuses at apply with `state_untrusted` as before.

### Stage 7 - Documentation / finalization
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
- Backups store config bytes + SHA-256 + ownership-state snapshot verified against one manifest
  snapshot (target/schema/state flag/sizes/hashes); only an identical verified config+state pair
  deduplicates, automatic/manual copies never refresh an earlier manual manifest, and retention
  removes only verified own copies after success. Restore confirms both config and state, resets
  ownership explicitly on legacy document replacement, and reports success only for a consistent
  expected pair.
- Cost = effective input/output prices (discount applied) with optional cache read/standard write
  shares and tariffs + optional per-request price; no invented data-retention filter (not in public
  API).

## Residual notes / known limitations

- Local Python is only 3.12; Python 3.10/3.11/3.13 and Linux/macOS are covered by CI configuration
  and remote CI, while hands-on testing was performed on Windows 11.
- `scripts/uninstall.ps1` / `scripts/uninstall.sh` are covered by automated tests; the manual
  scheduler protocol covered Task Scheduler registration, status, forced/missed runs and dry-run.
  Battery execution, forced timeout termination, real retry after failure, log rotation at the
  size limit, crash between config write and ownership state, and concurrent log rotation were
  not exercised manually and remain documented limitations.
- Windows scheduled updates require interactive user logon and do not wake the computer.
- Data-retention/ZDR policy filter not available in public endpoints API.
- Reasoning tokens, one-hour cache writes, long-context overrides and other conditional tariffs
  not included in estimated cost; cache read/write shares are user-configured estimates.
