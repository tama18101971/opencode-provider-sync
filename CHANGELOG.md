# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Format-preserving TOML draft and V1 diagnostics (S14): `gui/draft.py` adds a shared,
  Qt-free `SettingsDraft` that keeps the original snapshot, BOM, newline style, source/current
  text, revision, dirty state, optional parsed document, validated `Settings` or `None`, and
  structured issues. `open_draft`, `edit_text`, `edit_value` and `validate_draft` never write
  files; text edits keep broken buffers and revision. Form edits mutate real TOMLKit document
  nodes and containers without a custom parser or fallback, preserving comments/trivia, ordering,
  inline/dotted forms, inline-table separator trivia after key insertion/deletion, quote styles,
  array element layout and comments including comment-delayed commas, exact numeric text, BOM, CRLF
  and the final newline. `None` deletes only the local key, and a no-op leaves draft bytes and revision
  untouched. Semantic validation is delegated exclusively to the shared
  `settings.parse_settings_bytes`; `UnknownSettingError` now carries code `unknown_setting` and
  exact tuple path segments from `_check_unknown`, rendered with `format_toml_path` for root,
  filter and dotted model-override IDs without changing existing CLI messages. Parser disagreement
  between TOMLKit and tomllib/tomli blocks the document; missing TOMLKit leaves text intact with an
  explicit diagnostic and no fallback parser. Optional `tomlkit.container`/`tomlkit.items` imports use
  targeted `# type: ignore[import-not-found, unused-ignore]` comments so CLI `mypy src` stays clean
  without the GUI extra while GUI mypy still validates against real TOMLKit; no runtime dependency or
  global `ignore_missing_imports` was added. New `tests/gui/test_draft.py` covers T1-T2 plus
  BOM/CRLF, mixed endings, inline/dotted/inline-table forms, dotted alias IDs, commented and
  delayed-comma arrays, unknown root/filter/override keys, broken text, no-op identity,
  revision/dirty/undo, exact price comparison, multiline strings, parser mismatch, missing TOMLKit
  and an AST-mutation proof for `edit_value`. No new dependencies; version remains 0.2.0.
- Read-only GUI overview and safe target discovery (S13): `gui/overview.py` adds the start page
  with working actions to choose an OpenCode configuration file, choose the tool TOML file and run
  the check again (synchronization and schedule buttons remain absent). It displays the selected
  configuration path, localized target source, TOML path and validation result, JSONC check result,
  legacy/v2 information, model and variant counters, ownership state and confirmed record count,
  `state.updated_at` explicitly labelled as the state modification time (not a successful sync
  timestamp; history is deferred to S22), cache enabled state and `ApiCache.stats` freshness
  counters, scheduler status from `Scheduler.status`, and warnings/errors. Unknown or unreadable
  TOML, JSONC, state, cache or schedule data is shown as unknown or as an error without automatic
  recovery. All core reads use typed services (`discover_configs`, `choose_write_target`,
  `inspect_target`, `load_settings`, `Scheduler.status`) without CLI subprocesses, update/network
  actions or file writes. On first show the check runs through the existing S12 `JobManager` with
  progress phases, cancellation between stages, recheck, target/TOML changes during a check,
  generation-based stale-result rejection and explicit loading/empty/error/cancelled states.
  Discovery disables project-config scanning for the GUI and never treats the working directory as
  a project or user configuration directory; system and inline configurations are not writable
  targets. Multiple targets (including a saved target or an existing saved target outside the
  discovered set) always open a selection dialog with the CLI proposal, a manual file button and
  safe cancel; an explicit GUI path is passed to core as `cli_config` and shown with a localized
  manual-source label. Missing configurations only propose the default new global path without
  creating files; target and TOML choices live only in `Session`. All new strings are in the ru/en
  `tr` catalogues, `tr_phase` localizes known progress phases without changing core phases, and
  the S11/S12 shell tests isolate their fixtures from the first-show check while an autouse GUI test
  fixture replaces `Scheduler.status`. First launch, check, cancellation and close leave the
  temporary profile unchanged; no new dependencies and version remains 0.2.0.
- Background GUI operations, progress and safe cancellation (S12): `gui/jobs.py` adds a
  thread-safe `CancelToken` backed by `threading.Event`, a `JobWorker(QObject)` running inside one
  `QThread`, and a `JobManager` allowing at most one active long operation with a single latest
  pending request. `MainWindow.start_job(kind, generation, work)` routes progress/completed/failed/
  finished through queued Qt signals so results and widget updates stay on the GUI thread; exactly
  one terminal result is emitted, unexpected worker exceptions become a safe status without a
  traceback, stale generations are ignored, and worker/QThread references are retained until both
  finish before cleanup. The common status row now shows running/phase/completed/cancelled/failed
  text via `tr` (both ru/en catalogues), progress bar updates and cancel availability that is
  disabled once the irreversible `commit` phase begins. Closing a window requests cancellation only
  for phases that allow it, defers close without blocking the event loop, drops pending work, and
  closes after the thread finishes; a commit that already started still completes as applied. Core
  cancellation (`api.py`, `services.py`, `sync.py`) adds checks before requests, between preparation
  stages, per model, before each retry attempt and immediately before commit; retry backoff waits
  interruptibly via `Event.wait` while preserving injected sleep seams; `_fetch_all_endpoints`
  keeps `network.max_concurrency`, bounds pending futures, stops submitting after cancellation and
  cancels unstarted futures while waiting for current I/O within existing timeouts. Cancelled
  preparation and pre-commit work leave config/state/backups untouched; rollback and commit safety
  guarantees are unchanged. No new dependencies; version remains 0.2.0.
- Optional desktop GUI entry point and Qt shell (S11): separate `gui` (`PySide6`, `tomlkit`) and
  `gui-test` (`pytest-qt`) extras keep the CLI free of Qt; `pyproject.toml` declares the
  `opencode-provider-sync-gui = "opencode_provider_sync.gui_entry:main"` GUI script. The lazy
  entry point has `main() -> int`, never imports Qt at CLI time, and reports a clear install hint
  with a non-zero exit code when the GUI extra is missing (using a native OS message when running
  without stderr on Windows while leaving unrelated import errors unmasked). The initial
  `QMainWindow` shell contains `QListWidget` navigation over six pages (overview, models and
  providers, synchronization, settings, backups, journal), a `QStackedWidget`, a common
  target/status/progress/cancel row, one per-window `Session`, and `tr(key, **params)` with
  built-in Russian and English startup catalogues whose placeholders are verified equal. The
  first launch and closing the window create no TOML, cache, backups, logs or preference files,
  perform no network/scheduler/sync work, and leave the CLI and existing core untouched. CI adds a
  GUI matrix (3 OS on Python 3.12, Windows on 3.10/3.13) with offscreen pytest-qt, full CLI+GUI
  mypy checks and a GUI dependency audit while the CLI matrix stays Qt-free; both READMEs document
  the optional GUI installation and development commands.
- Exact endpoint tag lists in the shared core and CLI (S10): `filters.include_endpoint_tags` and
  `filters.exclude_endpoint_tags` work globally and in per-model overrides. Values are trimmed and
  compared to the normalized `endpoint.tag` strictly as strings, including case; provider display
  names and base slugs are never matched (`a` does not match `a/q`), and existing
  `provider_matches` behavior is unchanged. Endpoints pass only when all existing filters pass,
  include is empty or contains the exact tag, and exclude does not contain it; exclusion wins on
  include/exclude conflicts with a visible reason. Favorite, sorting, `min_providers`,
  `max_providers` and `max_variants` rules are unchanged. Repeatable CLI flags
  `--include-endpoint-tag TAG` and `--exclude-endpoint-tag TAG` are accepted by `update` and
  `list-providers` (root or subcommand positions, rejected for other commands) and replace the
  corresponding effective settings list; explicit empty overrides cancel inherited lists. Missing
  configured tags stay in settings until explicitly removed and are reported as separate
  diagnostics, including for empty API responses. Local filters do not constrain Auto routing.
  `examples/config.toml` and both READMEs document the new keys/flags, both supported override
  `include_providers` forms without duplicate declaration, and the 0.2.0 incompatibility warning
  for new TOML keys (including scheduled runs).
- Quantization bit-width filters in the shared core and CLI (S09): `quantization_bits(raw)`
  recognizes only exact whitelisted labels after trim/casefold (`fp32`; `fp16`/`bf16`;
  `fp8`/`mxfp8`/`int8`/`q8`; `fp6`/`int6`/`q6`; `fp4`/`mxfp4`/`nvfp4`/`int4`/`q4`;
  `int3`/`q3`; `int2`/`q2`), with no guessing from digits, tags, names or versions and mixed
  formats left unknown. `filters.min_quantization_bits` (default 0, any integer >= 0) and
  `filters.allow_unknown_quantization` (default false) work globally and in per-model overrides;
  explicit `0`/`false` cancel inherited values. Exact `filters.quantizations` matching is unchanged
  and independent, both exclusion reasons accumulate, known low formats are never rescued by
  allowing unknown, and unknown/mixed formats are excluded only while a positive minimum is active.
  CLI `--min-quantization-bits N`, `--allow-unknown-quantization` and
  `--no-allow-unknown-quantization` are accepted by `update` and `list-providers` (root or after
  the subcommand, CLI overriding TOML global and per-model overrides) and explicitly rejected by
  other commands. Exclusion diagnostics include safe `quant_exact`, `quant_low(actual,minimum)`
  and `quant_unknown(minimum)` codes in the core DTO, `--explain`, JSON
  `excluded_providers.reasons` and the provider list, preserving raw values; missing quantization
  metadata remains protected by V2 when a minimum bit width is active, old cache/TOML behavior is
  preserved, and local filters do not change Auto routing semantics. `examples/config.toml` and
  READMEs document the new fields and flags.
- Manual backup and restore services (`recovery.py`): `list_copies`/`CopyRow` with per-copy
  integrity, ownership-state presence and safe issues (foreign shared-directory manifests stay
  hidden; unreadable manifests yield only a depersonalized warning), `create_copy`/`CopyResult`
  with dry-run/created/deduplicated/would_create/no_change statuses, `prepare_restore` and
  `apply_restore` for confirmed restores. `PreparedRestore` binds the concrete backup name,
  manifest/backup/state hashes and target/settings/state file versions; restore re-verifies
  everything under the target lock, creates and verifies a pre-restore backup, defers retention
  until success (including `keep=1`), refuses to delete untrusted ownership state, keeps the CLI
  prompt/latest/list/no-op behavior, allows restoring over a broken target with only a safe diff
  summary, and lets an explicit confirmed restore complete a pending recovery marker while
  preserving the old marker until the new pair is verified. Legacy manifests without a
  trustworthy `state_present` marker are reported; restoring a different document resets
  ownership as described below, while an identical legacy configuration remains a no-op. Manual
  creation uses the target lock and a short backup-directory lock and creates a separate copy
  when only the state snapshot changed instead of mutating an existing manifest.
- Protected pair commit (`recovery.py`): `commit_pair`/`CommitResult`, private crash-recovery
  marker (`check_recovery`, `recovery_marker_path`) and `apply_update` for confirmed GUI plans.
  The commit re-verifies target/state snapshots under the single target lock, verifies the
  pre-update backup bytes and ownership-state snapshot (including duplicate backups), refuses to
  overwrite unreadable/unsupported ownership state, writes a private marker only for paired
  config/state transitions, verifies the final pair, rolls back only exact own writes when state
  fails, preserves external changes, and returns structured `recovery_required`/`stale` statuses.
  Crash markers for a complete old or new pair are cleared by the next writer; mixed or unknown
  pairs block normal updates. CLI `--yes` uses the same internal commit with a single GET, and
  `UpdateResult.status`/scheduled logs use structured status instead of scanning output lines.
  `StateStore.prepare_state_bytes`/`write_prepared_bytes`/`validate_state_bytes` prepare exact
  state bytes once and keep existing `StateStore.save` fault-injection points working;
  `atomic_write_bytes` runs `before_replace` before every replace attempt.
- Read-only update planning: `prepare_update` builds a deterministic `PreparedUpdate`/`Preview`
  with `ModelDelta`, `VariantDecision` reason codes, safe `Issue` diagnostics, `Progress`
  callbacks, cancellation (`OperationCancelled`) and plan identity fingerprints covering file
  versions, effective settings, cache shares/tariffs, resource outcomes and final config/state
  semantics without writing cache, lock, state, logs or asking/printing. `parse_settings_bytes`
  validates exact TOML bytes; `PlanChanged` detects changed inputs and invalid TOML blocks
  preparation. `run_update` now uses the same planning path for dry-run and apply while keeping
  its output/exit behavior, and V2 protects existing variants when a required cache tariff
  disappears and would otherwise change selection.
- Shared read services (`services.py`): typed `TargetInfo`, `ModelRef`, `RunOverrides` and
  `Issue` DTOs plus `inspect_target`, `configured_models`, `effective_settings`, `make_client`,
  `catalog` and `inspect_providers`; CLI and update now use the same client construction,
  per-model override order (CLI excludes applied once) and endpoint fetch per unique API model id
  (aliases reuse one response). `list-providers` keeps `listing=True` relaxation while `update`
  and future GUI use real limits.
- `update --refresh`: bypasses fresh cache entries, fetches validated metadata once per needed
  resource, and updates the cache and its timestamp only after a successful checked response;
  failures keep the previous snapshot and timestamp. `--offline --refresh` is rejected before
  network or writes; `--dry-run` and `--no-cache` refresh without cache writes.
- Cache token pricing: `cost.cache_read_percent` and `cost.cache_write_percent` (finite numbers
  0..100, sum <= 100 after inheritance; default 0) with per-model overrides and Decimal-exact
  request cost calculation using effective cache read/standard write tariffs. `request_cost` and
  `priority` use the new estimate (unknown when a required tariff is missing); `--sort cache_read`
  and `--sort cache_write` sort by effective tariffs with unknown last. `list-providers
  --cache-prices` adds cache columns (plus a separate 1-hour write column when published) and
  `cache_read_price_per_million`, `cache_write_price_per_million`,
  `cache_write_1h_price_per_million` (decimal strings or `null`) inside provider JSON entries;
  default table/JSON output remains unchanged. `--explain` shows configured shares and missing
  tariff reasons; all-unknown estimates emit a deterministic-order warning.

### Changed

- Backup verification and retention (R6): manifests are verified against the actual snapshot
  (strict schema/target/state flag, config and state sizes/hashes, single manifest binding);
  same configuration with different state creates a separate copy and automatic/manual copies
  never refresh an earlier manual manifest (in-place refresh only with explicit
  `refresh_duplicate_state=True`). Copy creation re-checks both working files before publishing;
  backup verification is repeated before writing and manifests changed after creation are
  rejected. `BackupManager.prune` removes only verified own copies for the target, re-verifies
  immediately before unlink, preserves foreign/invalid files and defers cleanup until successful
  operations (`keep=1` keeps the last working copy on corrupt/failed new copies). Pending recovery
  markers forbid automatic cleanup and mixed-pair manual backups.
- Restore correctness and legacy reset (R6): restore succeeds only after both configuration and
  ownership state match expected values; matching JSONC alone no longer reports a no-op when state
  differs (the expected state is restored, with a pre-restore safety backup for the old pair).
  Legacy manifests without a trustworthy `state_present` flag reset ownership by removing the
  current state on document replacement (explicitly reported, original pair saved, next update
  treats restored variants as user-owned) and stop before writing if current state cannot be
  safely reset. Recovery markers are preserved on unconfirmed/mixed results, cleanup is skipped
  while a marker remains, and the block message refers only to the existing `restore` command.
- Restorable snapshot checks (F1/D1): restore, listing and retention share one strict suitability
  check (manifest/target/hash/state validation and the same strict OpenCode JSONC parser used by
  restore). Emergency copies of broken documents are preserved but marked as not restorable in
  `list_copies`/`backup --list` warnings, do not count toward `backups.keep` and cannot displace
  the last restorable copy (`keep=1`); restoring a valid copy over a broken working JSONC still
  succeeds. `restore --latest` reports an unsuitable newest copy and suggests explicit selection
  instead of silently choosing another copy.
- Recovery guidance (F1/D6): recovery and backup-block messages now point to `restore --list`
  with the same `--config`/`--settings` arguments and to explicit restoration by verified backup
  name, or explain that recovery remains blocked and requires manual inspection when no
  restorable verified copy exists. Unverified marker names are not included in messages.
- Ownership validation (F2/D2): live and backup ownership state now share one generator-consistent
  validator. A record is trusted only when its id has the `Provider: ` prefix and a label that the
  generator can derive from the stored provider name/tag (including duplicate-name suffixes and
  long-name normalization), has a non-empty provider name and single pin equal to the tag, a
  mandatory boolean `allow_fallbacks`, a consistent reasoning effort/settings/`require_parameters`
  shape, or the exact Auto shape. Manual variants whose id/pin body is impossible for the generator
  no longer receive ownership; untrusted live/backup state is preserved and never overwritten.
  Output from the real v0.2.0 generator remains accepted. (F2.1) The reserved Auto label check now
  uses the same case-insensitive comparison as the generator, so case variants of `Auto
  (OpenRouter)` without a suffix cannot claim ownership, while valid generator-suffixed conflicts
  and canonical Auto/reasoning variants remain accepted.
- Public preview decisions (F2/D4): unowned variants now use `variant_id=None` in
  `VariantDecision`/`ModelDelta`, and unverified ids are omitted from modified/duplicate conflict
  messages while managed decisions keep informative ids. The internal plan and the actual user
  variant in the configuration are unchanged.
- Manifest reason display (F2/D5): `list_copies`/`CopyRow`, `backup --list` and `restore --list`
  show manifest `reason` only for verified tool values (`manual`, `pre-update`, `pre-restore`) and
  use neutral `unknown`/`unverified` placeholders otherwise, without changing stored copies or
  manifests; diagnostics for non-restorable copies remain intact.
- Targeted A32.2 fixes (F4): pinned ownership labels whose full post-reasoning label equals the
  reserved Auto label case-insensitively (including composite provider/tag forms) are rejected while
  generator conflict suffixes remain accepted; settings paths supplied only through a real
  `FileVersion` are validated in update planning/apply and direct `commit_pair` before GET, lock,
  logging or writes (synthetic `<arguments>` stays pathless); untrusted ownership-state diagnostics
  no longer quote untrusted variant ids; recovery/backup/restore guidance and preparation account
  for an untrusted current state that restore would have to replace or remove, offering
  `restore --list` and manual inspection instead of promising an impossible restore.
- Backup retention (`BackupManager.prune`) can protect named copies and never removes protected
  names; `BackupManager.resolve` rejects ambiguous stems; `BackupManager.create` accepts
  `refresh_duplicate_state=False`/`prune=False` for manual creation and deferred retention while
  preserving the historical duplicate-state refresh only for explicit calls. Backup
  creation/pruning and restore now use the backup-directory lock in addition to the target lock.
- Update application now commits configuration and ownership state as one protected pair: no
  JSONC write or backup is created when the variant array is unchanged (state-only updates write
  only state), changed plans/prices/cache TTL invalidate GUI confirmation, and price/order
  changes are re-evaluated before commit. `PreparedUpdate` carries the state snapshot and
  unreadable state files are reported as errors instead of being treated as absent.
- Safe diff/output: `make_redacted_diff` now builds a safe projection from verified
  JSONC ASTs instead of redacting raw lines, preserving only managed variant ids,
  `body.provider.only`, `allow_fallbacks`, `sort`, `require_parameters` and
  `settings.reasoning.effort` in known contexts; user variants, unknown fields,
  comments, arbitrary arrays and secret values are hidden and hidden-area changes
  are reported as a summary. Invalid JSONC yields a safe summary only, and
  `UpdateResult` no longer exposes raw old/new configuration text. `setup_logging`
  and CLI refuse `logging.file` paths that collide with the OpenCode target, tool
  settings, ownership state, last-target or scheduled log files before opening a
  file handler (including symlink/normalized-path collisions).
- Metadata reliability (V2): endpoint responses must identify the requested model, match a
  declared `Content-Length` before decoding, and reject duplicate tags, broken rows, foreign or
  missing IDs; malformed/partial responses are never cached as fresh and stale fallback after a
  network error carries a `fallback_reason` code (`network_error`, `timeout`, `rate_limited`,
  `http_error`, `invalid_response`, `incomplete_response`) and cannot remove or replace existing
  variants. Missing or damaged optional endpoint/model metadata is recorded as incompleteness
  markers in the normalized cache; destructive selection changes that depend on such fields are
  skipped for the affected model with its state preserved, while reliable models continue.
  Confirmed endpoint disappearance (including tag reuse for the same id) remains allowed, and
  managed variants without a saved endpoint tag are never treated as confirmed removals.
- Untrusted OpenRouter response and cache hardening: HTTP 404 is treated as model absence only when
  the failing request URL matches the exact requested resource (foreign/redirected 404s are errors
  and keep variants); invalid or contradictory `Content-Length` values and duplicate JSON object
  keys are rejected (a missing length header remains valid); normalized endpoint/model cache entries
  are strictly validated for IDs, types and significant fields before use, and legacy entries
  without completeness markers report uncertain `supported_parameters`/`context_length`/
  `quantization`/`reasoning` fields. Cache reads and stats also reject duplicate JSON keys.
- Stale catalog fallback after a network error no longer authorizes `--free-only` changes to
  dependent models (variants and ownership state are preserved), while explicit offline stale
  snapshots retain their existing behavior; a foreign 404 or damaged response for one model keeps
  that model unchanged without blocking independent models. Confirmed exact 404 removal remains.
- Endpoint normalization now preserves cache-write tariffs: `input_cache_read`,
  `input_cache_write` and `input_cache_write_1h` become effective `cache_read_price`,
  `cache_write_price` and `cache_write_1h_price` (discount applied once; missing/invalid values
  are `None`, explicit zero and fully discounted known rates are kept); old cache entries without
  write tariffs still read with `None` and no schema change.
- Long provider labels that collide at the 80-character limit now reserve room for the numeric
  suffix, making variant id generation finite.
- Ownership state loading and validation (live and backup) now share one strict parser that rejects
  duplicate JSON keys, non-finite constants, boolean/non-integer schemas, relative or foreign
  target paths, invalid model keys/API IDs, and variant records whose `spec.id` does not match the
  variant key or whose spec does not match the generated pinned, Auto or reasoning shape (a pinned
  provider tag must equal the single `body.provider.only` pin). Invalid records are not treated as
  ownership and untrusted state is never overwritten.
- Update planning now uses the exact configuration and ownership-state snapshot bytes measured for
  plan versions (no second read of a missing target or state), and alias keys whose key matches a
  requested API model id from CLI, TOML or a model selector are refused before any network request
  or write.
- Alias `modelID` changes no longer transfer ownership to variants created for another API model.
- Atomic replacement re-checks the expected snapshot before every retry attempt, and rollback after
  a state write failure only reverts bytes that match what was just written, leaving external edits
  and foreign new files untouched.
- Update planning and commit now use one verified settings snapshot: when a TOML path exists,
  settings come from the checked file bytes and a conflicting `Settings` object is rejected before
  planning, locking or writing; allowed CLI overrides are linked explicitly and the confirmed
  snapshot drives plan identity, lock timeout, backup directory/retention and commit. Read-only
  preview captures client/cache/fallback/retry logs as local `Issue` entries without writing cache
  files or already-connected log handlers, and injected clients cannot weaken requested
  offline/refresh/no-cache policy. The protected pair commit re-verifies TOML, configuration and
  ownership-state versions after backup creation and before the first write (including
  order-only changes); CLI `--yes` keeps its single-GET path and no-TOML usage is unchanged.
- Update and restore diffs now project variant fields only when R1 ownership is confirmed separately
  for each side of the comparison; otherwise only the hidden-change summary is shown. The public
  `make_redacted_diff(old_text, new_text, path)` signature remains compatible.
- Displayed configuration previews, CLI output, errors, logs and scheduled logs now redact
  `{env:...}`/`{file:...}` references, tokens and control characters; API transport errors omit
  response content, and damaged or foreign backup manifests expose only validated fields or a safe
  reason code.
- Configuration targets and the actual tool settings TOML path (standard or `--settings`) are
  rejected before any lock, log write/rotation, service-file change or configuration/state write
  when either role collides (normalized paths, real paths and `samefile`) with the other role, the
  target configuration, ownership state, last-target file, target or backup-directory lock,
  recovery marker, configured log, or scheduled-update log and its rotation files; the same check
  runs in CLI loading and in update/backup/restore/commit entry points.
- If remembering the last target fails after a confirmed update or restore, the successful
  `applied` result, exit code and config/state pair are preserved and a safe `last_target_failed`
  warning is exposed in `CommitResult.issues`/`UpdateResult.warnings` and CLI output without
  revealing exception text; no warning is emitted when the saved target already matches.
- Pair rollback now requires a confirmed replacement by the current commit and an unchanged
  expected config/state pair re-checked before every rollback attempt; external writes matching
  expected new bytes before replacement, external new targets, unknown replace outcomes and
  external state edits are preserved with the recovery marker instead of being rolled back; a
  newly created target without a verified backup copy is also preserved with the marker and
  returns `recovery_required` when state cannot be written.
- Post-commit results are separated from maintenance failures: progress/notification callback
  exceptions after a confirmed commit are reported as warnings instead of `cancelled`, backup prune
  or scheduled-log maintenance errors keep the applied result, and no-change `apply_update` results
  with model failures retain exit code 1.

### Fixed

- BF1/B1: repeated `--include-endpoint-tag` and `--exclude-endpoint-tag` values given before and
  after the `update`/`list-providers` command name are merged in argument order instead of the
  subcommand list overwriting the root list. The merged CLI list replaces the effective TOML list
  once, preserving absent-versus-empty clearing, and unsupported commands still reject both flags.
- BF1/B2: `min_providers` shortfall is carried from selection planning to public diagnostics.
  Preview decisions for managed variants of endpoints that passed filters and for managed Auto use
  `min_providers_not_met` with actual selected count and required minimum, filtered/reasoning/limit
  exclusions keep their primary reasons, existing endpoints are never marked absent, and preview
  issues plus CLI `--explain`/warnings explain that passing variants and Auto will be removed.
  `min_providers` selection/generation semantics, V2 metadata protection, ownership checks and user
  variants are unchanged.

## [0.2.0] - 2026-12-16

### Added

- Combined provider routing + OpenRouter reasoning effort in one variant:
  `[reasoning] mode = "disabled" | "fixed" | "matrix"`, `default_effort`, `efforts`,
  `unsupported_policy = "skip" | "include_unknown" | "error"`.
- Variant ids such as `Provider: Fireworks Spot | High`, `Provider: Auto (OpenRouter) | High`;
  outgoing request verified with OpenCode CLI 2.2.6 capture: `provider` pin and
  `reasoning.effort` are sent together.
- Reasoning capability checks from public `/models` metadata (`supported_efforts`, `mandatory`,
  ...) plus endpoint `supported_parameters`; distinguishes supported / unsupported / unknown and
  never silently substitutes effort or provider.
- Auto reasoning variants set `provider.require_parameters = true`; pinned variants with
  `routing.allow_fallbacks = true` do the same.
- `max_providers` endpoint limit (0 = unlimited) applied after filters/sorting; deterministic
  cost tie-breaks; Auto not counted; distinct endpoints of the same provider count separately.
- `max_variants` managed-variant limit including Auto; deterministic truncation with warnings;
  mandatory `always_include_providers` variants protected; user variants never removed; long-list
  warning for desktop selector usability.
- `always_include_providers` favorite endpoint reservation within `max_providers`; favorites
  never bypass include/exclude/filter/reasoning constraints and report exact skip reasons.
- Per-model overrides via `[model_overrides."<model>"]` for limits, sorting, provider lists,
  filters, cost, routing and reasoning; lists replace (empty clears), unspecified values inherit;
  unknown keys and invalid types rejected.
- `list-providers --explain` and JSON diagnostics: filters, exclusions, selection after
  `max_providers`, favorites, reasoning capability support, planned variant counts.
- `update --explain` and dry-run summaries with endpoint/reasoning/auto counts and warning details;
  `status` shows reasoning mode, limits and model overrides.
- Opt-in capture regression test (`OPENCODE_PROVIDER_SYNC_RUN_OPENCODE_CAPTURE=1`) using a local
  server and isolated HOME with real OpenCode CLI; no paid inference requests.
- Expanded test suite for reasoning modes, capability policies, limits, favorites, overrides,
  migration and CLI diagnostics; documentation updated in English/Russian with ready-made
  configurations.

- Persistent rotating scheduled-update log (`scheduled-update.log` in the tool log directory):
  every non-dry-run `update` run (including `--quiet` scheduled runs) records start/finish
  timestamps, version, result, exit code, duration, model and variant counters, no-changes message,
  cache usage, target path, warnings and errors; redacted, bounded (default 1 MiB, 3 archives;
  `logging.scheduled_max_bytes` / `logging.scheduled_backup_count`); `status` shows the log path
  and the last result.
- Windows Task Scheduler hardening: status uses structured PowerShell 5.1 results and error
  categories/HRESULTs instead of localized `schtasks.exe` text, decodes OEM/UTF encodings safely
  across locales (CP866/CP1251 are not shadowed by Western OEM/ANSI code pages),
  and distinguishes installed / not installed / access denied / other errors. Install uses static
  PowerShell scripts with values passed via environment variables (no admin, Interactive logon,
  LeastPrivilege) and sets `StartWhenAvailable=true`, `WakeToRun=false`, battery start/finish
  enabled, `MultipleInstances=IgnoreNew`, `ExecutionTimeLimit=PT15M`, `RestartCount=3`,
  `RestartInterval=PT5M`; re-registration is idempotent and `--dry-run` changes nothing.
  Repeated/absent-task uninstall remains a successful no-op without masking access/system errors.

### Changed

- `update`/`list-providers` fetch the public model catalog when reasoning is enabled to determine
  reasoning capability; metadata failures keep existing variants.
- Diff redaction allow-lists structural `effort`/`require_parameters` keys so reasoning variants
  are visible in diffs (other non-allowlisted values remain redacted).
- Cron/launchd scheduled commands no longer redirect console output into `scheduled-update.log`
  (the CLI writes the rotating log itself); Linux/macOS streams go to `/dev/null` to avoid a second
  unbounded log file.
- Windows `status` now reports `Scheduled task '<name>': installed` or `not installed` instead of
  the first localized output line; `status` also displays the scheduled-update log path and last
  result.

### Fixed

- Windows Task Scheduler status no longer depends on localized `schtasks.exe` output and no longer
  reports the first output line as the status; installed/not-installed/access-denied/other errors
  are distinguished, and uninstall no longer masks access errors as "not installed" (D1 found in
  manual smoke testing).

### Backward compatibility

- Existing v0.1.0 `config.toml` and OpenCode configs need no migration; reasoning defaults to
  `disabled` and generated ids/bodies are unchanged in that mode. Old `config.toml` files without
  `logging.scheduled_max_bytes` / `logging.scheduled_backup_count` use the documented defaults.
- Ownership state schema remains 1; switching modes migrates only tool-owned variant ids and
  leaves user/built-in variants untouched.
- Existing Windows Task Scheduler tasks keep their old settings until re-registered; run
  `opencode-provider-sync install-schedule --yes` once after upgrading to apply the hardened
  defaults (`StartWhenAvailable`, power settings, `PT15M`, restart policy). Existing OpenCode
  configuration is not modified by re-registration.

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
