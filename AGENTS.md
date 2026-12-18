<!-- codex-orchestrator:begin -->
## Локальный Skill orchestrator

Если текущее задание начинается с отдельной команды `$orchestrator`, в том числе в новой сессии, прочитай `.agents/skills/orchestrator/SKILL.md` относительно корня проекта и выполни его инструкции. Цитата, пример и просьба изменить сам Skill не активируют режим. Без явной команды работай в обычном режиме. Если файл Skill недоступен, сообщи об этом и остановись до запуска исполнителя.
<!-- codex-orchestrator:end -->
# AGENTS.md — guide for AI agents and contributors

## Project

`opencode-provider-sync` is a Python 3.10+ CLI that maintains OpenRouter provider-choice variants
in OpenCode 2.2.6+ configuration (`providers.openrouter.models.<model>.variants`). It is a fork of
`Arnaud-Mat/opencode-openrouter-providers` (MIT). See `docs/UPSTREAM_AUDIT.md` for the rationale
behind the v2 format and safety design.

## Golden rules

1. **Never modify a real user's OpenCode configuration, state, or scheduled tasks while developing
   or testing.** Use `tmp_path` / `OPENCODE_PROVIDER_SYNC_HOME` / isolated `USERPROFILE` and
   `XDG_CONFIG_HOME`. Scheduler tests must mock `subprocess.run`; CLI schedule tests must use
   `--dry-run` or a fake `Scheduler`. Integration tests only use public GET requests and temp dirs.
2. Do not install scheduled tasks, publish packages, push to remotes, or create releases without
   explicit permission.
3. Preserve upstream MIT license notices in `LICENSE`.
4. Only talk to `https://openrouter.ai` public endpoints; never read or transmit API keys; never
   use `eval`/`exec`; never parse JSONC with regexes.
5. Do not weaken safety for convenience: unknown/unreadable ownership means user-owned; API
   errors/empty/partial responses never delete variants; stale cache never deletes without
   explicit permission.

## Layout

- `src/opencode_provider_sync/` — package (see module docstrings).
  - `jsonc.py` — span-preserving JSONC parser/AST/formatting helpers.
  - `config.py` — OpenCode config document, structural validation, surgical variant edits.
  - `settings.py` — TOML tool settings, `paths.py` — app dirs/target ids.
  - `discovery.py` — OpenCode config discovery and target selection.
  - `api.py` — OpenRouter client (validation/retry/cache integration), `cache.py`.
  - `providers.py` — endpoint models, reasoning metadata, filters, sorting, cost; `variants.py` —
    variant specs; `selection.py` — deterministic selection/reasoning/limits/favorites pipeline.
  - `state.py` — ownership state, last target, file lock.
  - `backup.py` — backups/manifests/restore primitives; `transaction.py` — atomic writes.
  - `sync.py` — update engine; `cli.py` — argparse CLI; `scheduler.py` — Windows/cron/launchd.
  - `logging_utils.py` — logging setup and secret redaction.
- `tests/` — pytest suite using local mocks/fakes; `test_integration_openrouter.py` is opt-in.
- `scripts/` — PowerShell and POSIX installers/uninstallers.
- `examples/` — example TOML and before/after OpenCode JSONC.
- `docs/UPSTREAM_AUDIT.md` — upstream analysis and OpenCode compatibility findings.
- `IMPLEMENTATION_PLAN.md`, `PROGRESS.md` — plan and working log.

## Development commands

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\ruff.exe format --check src tests
.\.venv\Scripts\ruff.exe check src tests
.\.venv\Scripts\mypy.exe src
.\.venv\Scripts\pytest.exe -q
# Optional live public-API test (no key needed):
$env:OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION='1'; .\.venv\Scripts\pytest.exe tests\test_integration_openrouter.py -q
```

On POSIX use `.venv/bin/...` instead. Build check: `python -m build`, install the wheel in a fresh
isolated venv and run `opencode-provider-sync --version`.

## Conventions

- Standard library only; `tomli` is the single conditional dependency for Python 3.10.
- Type hints everywhere (`mypy src` must pass), `pathlib`, frozen dataclasses for value objects,
  line length 100 (ruff format).
- Keep changes minimal and consistent with existing module boundaries; avoid new dependencies.
- Every safety behaviour should have a test; mock OpenRouter responses locally.
- Update `PROGRESS.md` / `CHANGELOG.md` when behaviour changes; keep READMEs in sync with actual
  CLI flags and formats.
