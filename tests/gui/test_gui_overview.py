"""S13: overview page, safe discovery, target choice and background checks."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtWidgets import QFileDialog  # noqa: E402

from opencode_provider_sync.cache import ApiCache  # noqa: E402
from opencode_provider_sync.errors import SchedulerError  # noqa: E402
from opencode_provider_sync.gui import overview as overview_module  # noqa: E402
from opencode_provider_sync.gui.i18n import tr  # noqa: E402
from opencode_provider_sync.gui.overview import OverviewPage  # noqa: E402
from opencode_provider_sync.gui.window import MainWindow, Session  # noqa: E402
from opencode_provider_sync.scheduler import Scheduler, ScheduleResult  # noqa: E402
from opencode_provider_sync.services import Issue, TargetInfo  # noqa: E402
from opencode_provider_sync.state import (  # noqa: E402
    LastTargetStore,
    ModelRecord,
    StateStore,
    TargetState,
    VariantRecord,
)

MODEL = "deepseek/test-model"
OTHER_MODEL = "other/model"


def _snapshot(root: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        key = path.relative_to(root).as_posix()
        if path.is_dir():
            result[key + "/"] = None
        else:
            result[key] = path.read_bytes()
    return result


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config_data(*, legacy: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "model": "openrouter/reference/model",
        "providers": {
            "openrouter": {
                "models": {
                    "alias-key": {
                        "modelID": MODEL,
                        "variants": [
                            {
                                "id": "Provider: Alpha",
                                "body": {"provider": {"only": ["alpha/fp8"]}},
                            },
                            {"id": "Provider: Beta"},
                        ],
                    },
                    OTHER_MODEL: {"variants": []},
                }
            }
        },
        "theme": "my-theme",
    }
    if legacy:
        data["provider"] = {
            "openrouter": {
                "models": {"legacy/model": {"variants": {"Old": {"provider": {"only": ["x"]}}}}}
            }
        }
    return data


def _write_config(path: Path, *, legacy: bool = True) -> None:
    _write(path, json.dumps(_config_data(legacy=legacy), indent=2) + "\n")


def _global_config(isolated_env: Any, name: str = "opencode.jsonc") -> Path:
    return isolated_env.xdg / "opencode" / name


def _default_new_config(isolated_env: Any) -> Path:
    return (isolated_env.xdg / "opencode" / "opencode.jsonc").absolute()


def _wait_idle(qtbot: Any, window: MainWindow, timeout: int = 5000) -> None:
    qtbot.waitUntil(
        lambda: (
            not window.jobs.is_busy
            and not window.jobs.has_active_job
            and window.session.active_job is None
        ),
        timeout=timeout,
    )
    overview = window.overview
    assert overview is not None
    qtbot.waitUntil(lambda: not overview.is_loading, timeout=timeout)
    qtbot.wait(10)


def _make_window(
    qtbot: Any,
    isolated_env: Any,
    *,
    language: str = "ru",
    auto_discover: bool = True,
) -> MainWindow:
    session = Session(
        paths=isolated_env.paths,
        settings_path=isolated_env.paths.settings_file,
        language=language,
        auto_discover=auto_discover,
    )
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    if auto_discover:
        _wait_idle(qtbot, window)
    else:
        qtbot.wait(10)
    return window


def _overview(window: MainWindow) -> OverviewPage:
    assert window.overview is not None
    return window.overview


def test_no_configs_suggests_default_path_without_creating_files(
    isolated_env: Any, qtbot: Any
) -> None:
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        expected = _default_new_config(isolated_env)
        assert window.session.selected_target == expected
        assert window.session.selected_source == "default new global config"
        assert overview.target_path_label.text() == str(expected)
        assert overview.target_source_label.text() == tr(
            "overview.source.default_new", language="ru"
        )
        assert overview.config_status_label.text() == tr("overview.not_created", language="ru")
        assert overview.settings_status_label.text() == tr(
            "overview.settings.missing_defaults", language="ru"
        )
        assert overview.schedule_label.text() == tr(
            "overview.schedule.not_installed",
            language="ru",
            task="OpenCodeProviderSync",
        )
        assert overview.state_label.text() == tr("overview.state.ready", language="ru")
        assert not expected.exists()
        assert not isolated_env.paths.settings_file.exists()
        assert not isolated_env.paths.state_dir.exists()
        assert not isolated_env.paths.cache_dir.exists()
        assert not isolated_env.paths.backup_dir.exists()
        assert not isolated_env.paths.log_dir.exists()
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_single_available_target_is_selected_and_inspected_read_only(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    store = StateStore(isolated_env.paths, target)
    store.save(
        TargetState(
            target=str(target),
            models={
                MODEL: ModelRecord(
                    api_model_id=MODEL,
                    variants={
                        "Provider: Alpha": VariantRecord(
                            tag="alpha/fp8",
                            provider_name="Alpha",
                            spec={
                                "id": "Provider: Alpha",
                                "body": {
                                    "provider": {
                                        "only": ["alpha/fp8"],
                                        "allow_fallbacks": False,
                                    }
                                },
                            },
                        )
                    },
                )
            },
        )
    )
    cache = ApiCache(isolated_env.paths.cache_dir, ttl_seconds=3600)
    assert cache.set("models", {"models": [], "incomplete_fields": []})
    state_updated = store.load()[0].updated_at
    assert state_updated is not None

    def status(self: Any, *, task_name: str) -> ScheduleResult:
        return ScheduleResult(
            True,
            "test",
            "status",
            f"Scheduled task {task_name!r}: installed",
            installed=True,
        )

    monkeypatch.setattr(Scheduler, "status", status)
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert window.session.selected_target == target.absolute()
        assert window.session.selected_source.startswith("only discovered writable config")
        assert overview.target_source_label.text() == tr("overview.source.only", language="ru")
        assert overview.config_status_label.text() == tr("overview.valid", language="ru")
        assert overview.legacy_label.text() == tr(
            "overview.legacy.found",
            language="ru",
            count=1,
            models="legacy/model",
        )
        assert overview.models_label.text() == tr(
            "overview.models.counts",
            language="ru",
            v2=2,
            legacy=1,
            references=1,
        )
        assert overview.variants_label.text() == tr(
            "overview.variants.count", language="ru", count=2
        )
        assert overview.ownership_label.text() == tr(
            "overview.ownership.records", language="ru", count=1
        )
        assert overview.ownership_updated_label.text() == state_updated
        assert "synch" not in overview.ownership_updated_label.text().lower()
        assert overview.cache_label.text() == tr(
            "overview.cache.summary",
            language="ru",
            entries=1,
            fresh=1,
            stale=0,
        )
        assert overview.schedule_label.text() == tr(
            "overview.schedule.installed",
            language="ru",
            task="OpenCodeProviderSync",
        )
        assert tr("issue.discovery_project_disabled", language="ru") in (
            overview.issues_label.text()
        )
        assert overview.state_label.text() == tr("overview.state.ready", language="ru")
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_multiple_targets_with_saved_require_explicit_choice(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _global_config(isolated_env, "opencode.json")
    second = _global_config(isolated_env, "opencode.jsonc")
    _write_config(first)
    _write_config(second)
    LastTargetStore(isolated_env.paths).save(second)
    before = _snapshot(isolated_env.root)
    calls: list[tuple[tuple[Path, ...], Path | None, str | None, str | None]] = []

    def choose(
        self: OverviewPage,
        candidates: Any,
        proposed_target: Path | None,
        proposed_source: str | None,
        saved_target: str | None,
    ) -> Path | None:
        calls.append(
            (
                tuple(candidate.path for candidate in candidates),
                proposed_target,
                proposed_source,
                saved_target,
            )
        )
        return second

    monkeypatch.setattr(OverviewPage, "choose_target_from_dialog", choose)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert len(calls) == 1
        candidate_paths, proposed, proposed_source, saved = calls[0]
        assert set(candidate_paths) == {first.absolute(), second.absolute()}
        assert proposed == second.absolute()
        assert proposed_source == "saved target"
        assert saved == str(second.absolute())
        assert window.session.selected_target == second.absolute()
        assert window.session.selected_source == "command line --config"
        assert overview.target_source_label.text() == tr("overview.source.manual", language="ru")
        assert overview.saved_target_label.text() == str(second.absolute())
        assert overview.config_status_label.text() == tr("overview.valid", language="ru")
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_saved_target_outside_discovery_plus_another_target_requires_choice(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    discovered = _global_config(isolated_env)
    _write_config(discovered)
    saved = isolated_env.root / "elsewhere" / "saved.jsonc"
    _write_config(saved)
    LastTargetStore(isolated_env.paths).save(saved)
    before = _snapshot(isolated_env.root)
    calls: list[tuple[Path | None, str | None, str | None]] = []

    def choose(
        self: OverviewPage,
        candidates: Any,
        proposed_target: Path | None,
        proposed_source: str | None,
        saved_target: str | None,
    ) -> Path | None:
        calls.append((proposed_target, proposed_source, saved_target))
        assert len(tuple(candidates)) == 1
        return saved

    monkeypatch.setattr(OverviewPage, "choose_target_from_dialog", choose)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert calls == [(saved.absolute(), "saved target", str(saved.absolute()))]
        assert window.session.selected_target == saved.absolute()
        assert window.session.selected_source == "command line --config"
        assert overview.saved_target_label.text() == str(saved.absolute())
        assert overview.config_status_label.text() == tr("overview.valid", language="ru")
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()


def test_multiple_targets_dialog_cancel_selects_nothing(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _global_config(isolated_env, "opencode.json")
    second = _global_config(isolated_env, "opencode.jsonc")
    _write_config(first)
    _write_config(second)
    LastTargetStore(isolated_env.paths).save(second)
    before = _snapshot(isolated_env.root)
    calls: list[int] = []

    def choose(
        self: OverviewPage,
        candidates: Any,
        proposed_target: Path | None,
        proposed_source: str | None,
        saved_target: str | None,
    ) -> Path | None:
        calls.append(len(tuple(candidates)))
        return None

    monkeypatch.setattr(OverviewPage, "choose_target_from_dialog", choose)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert calls == [2]
        assert window.session.selected_target is None
        assert window.session.selected_source is None
        assert overview.target_path_label.text() == tr("overview.not_selected", language="ru")
        assert overview.saved_target_label.text() == str(second.absolute())
        assert overview.state_label.text() == tr(
            "overview.state.selection_cancelled", language="ru"
        )
        assert overview.config_status_label.text() == tr("overview.not_selected", language="ru")
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_manual_target_path_uses_cli_config_and_gui_source_label(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = isolated_env.project / "manual.jsonc"
    _write_config(target)
    before = _snapshot(isolated_env.root)
    calls: list[dict[str, Any]] = []
    real_choose = overview_module.choose_write_target

    def spy_choose(discovery: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return real_choose(discovery, **kwargs)

    monkeypatch.setattr(overview_module, "choose_write_target", spy_choose)
    window = _make_window(qtbot, isolated_env, auto_discover=False)
    try:
        overview = _overview(window)
        assert overview.state_label.text() == tr("overview.state.empty", language="ru")
        overview.select_target_path(target)
        _wait_idle(qtbot, window)
        assert calls
        assert calls[0]["cli_config"] == str(target.absolute())
        assert calls[0]["interactive"] is False
        assert calls[0]["allow_prompt"] is False
        assert window.session.selected_target == target.absolute()
        assert window.session.selected_source == "command line --config"
        assert overview.target_source_label.text() == tr("overview.source.manual", language="ru")
        assert str(target.absolute()) in window.target_label.text()
        assert overview.config_status_label.text() == tr("overview.valid", language="ru")
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_manual_target_button_selects_file_and_cancel_changes_nothing(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = isolated_env.project / "manual.jsonc"
    _write_config(target)
    window = _make_window(qtbot, isolated_env, auto_discover=False)
    try:
        overview = _overview(window)
        before = _snapshot(isolated_env.root)
        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileName",
            lambda *args, **kwargs: ("", ""),
        )
        overview.choose_target_button.click()
        qtbot.wait(10)
        assert window.session.selected_target is None
        assert overview.state_label.text() == tr("overview.state.empty", language="ru")
        assert _snapshot(isolated_env.root) == before

        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileName",
            lambda *args, **kwargs: (str(target), ""),
        )
        overview.choose_target_button.click()
        _wait_idle(qtbot, window)
        assert window.session.selected_target == target.absolute()
        assert window.session.selected_source == "command line --config"
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()


def test_directory_instead_of_file_is_rejected_and_previous_selection_kept(
    isolated_env: Any, qtbot: Any
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        before = _snapshot(isolated_env.root)
        generation = window.session.generation
        previous_source = window.session.selected_source
        overview.select_target_path(isolated_env.project)
        qtbot.wait(10)
        assert window.session.selected_target == target.absolute()
        assert window.session.selected_source == previous_source
        assert window.session.generation == generation
        assert overview.state_label.text() == tr("overview.state.action_error", language="ru")
        assert "каталог" in overview.issues_label.text().lower()
        assert str(isolated_env.project.absolute()) in overview.issues_label.text()
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()


def test_unavailable_saved_target_shows_error_without_writes(isolated_env: Any, qtbot: Any) -> None:
    _write_config(_global_config(isolated_env))
    LastTargetStore(isolated_env.paths).save(isolated_env.project)
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert window.session.selected_target is None
        assert overview.state_label.text() == tr(
            "overview.state.completed_with_errors", language="ru"
        )
        issues_text = overview.issues_label.text()
        assert "каталог" in issues_text.lower()
        assert str(isolated_env.project) in issues_text
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_unreadable_target_error_is_displayed(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    before = _snapshot(isolated_env.root)

    def unavailable(path: Path, settings: Any, paths: Any) -> TargetInfo:
        return TargetInfo(
            path=path,
            exists=True,
            valid=False,
            encoding=None,
            model_refs=(),
            variant_count=0,
            state_record_count=0,
            state_updated_at=None,
            cache_stats={"entries": 0, "fresh": 0, "stale": 0},
            issues=(
                Issue(
                    code="config_invalid",
                    severity="error",
                    message="Cannot read configuration: permission denied",
                    field="configuration",
                ),
            ),
        )

    monkeypatch.setattr(overview_module, "inspect_target", unavailable)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert overview.config_status_label.text() == tr("overview.invalid", language="ru")
        assert "permission denied" in overview.issues_label.text()
        assert (
            tr(
                "issue.config_invalid",
                language="ru",
                detail="Cannot read configuration: permission denied",
            )
            in overview.issues_label.text()
        )
        assert overview.state_label.text() == tr(
            "overview.state.completed_with_errors", language="ru"
        )
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()


def test_system_and_inline_configs_are_not_writable_targets(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_file = isolated_env.root / "programdata" / "opencode" / "opencode.json"
    _write(system_file, json.dumps(_config_data(legacy=False), indent=2) + "\n")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"model":"openrouter/a/b"}')
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        expected = _default_new_config(isolated_env)
        assert window.session.selected_target == expected
        assert window.session.selected_target != system_file.absolute()
        assert window.session.selected_source == "default new global config"
        assert overview.target_source_label.text() == tr(
            "overview.source.default_new", language="ru"
        )
        issues_text = overview.issues_label.text()
        assert (
            tr(
                "issue.system_config_read_only",
                language="ru",
                path=str(system_file.absolute()),
            )
            in issues_text
        )
        assert tr("issue.inline_config_content", language="ru") in issues_text
        assert not expected.exists()
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_system_config_cannot_be_selected_through_explicit_environment_path(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_file = isolated_env.root / "programdata" / "opencode" / "opencode.json"
    _write_config(system_file)
    monkeypatch.setenv("OPENCODE_CONFIG", str(system_file))
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert window.session.selected_target is None
        assert overview.snapshot is not None
        assert any(issue.code == "system_target" for issue in overview.snapshot.issues)
        overview.select_target_path(system_file)
        assert window.session.selected_target is None
        assert overview.state_label.text() == tr("overview.state.action_error", language="ru")
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_missing_default_toml_uses_defaults_without_creating_file(
    isolated_env: Any, qtbot: Any
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert overview.settings_path_label.text() == str(isolated_env.paths.settings_file)
        assert overview.settings_status_label.text() == tr(
            "overview.settings.missing_defaults", language="ru"
        )
        assert overview.config_status_label.text() == tr("overview.valid", language="ru")
        assert overview.schedule_label.text() == tr(
            "overview.schedule.not_installed",
            language="ru",
            task="OpenCodeProviderSync",
        )
        assert not isolated_env.paths.settings_file.exists()
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()


def test_manual_toml_selection_and_missing_manual_toml(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    settings_file = isolated_env.root / "custom.toml"
    _write(settings_file, "[cache]\nttl_hours = 2\n")
    window = _make_window(qtbot, isolated_env, auto_discover=True)
    try:
        overview = _overview(window)
        before = _snapshot(isolated_env.root)
        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileName",
            lambda *args, **kwargs: (str(settings_file), ""),
        )
        overview.choose_settings_button.click()
        _wait_idle(qtbot, window)
        assert window.session.settings_path == settings_file.absolute()
        assert window.session.settings_explicit is True
        assert overview.settings_path_label.text() == str(settings_file.absolute())
        assert overview.settings_status_label.text() == tr("overview.settings.valid", language="ru")
        assert overview.snapshot is not None
        assert overview.snapshot.settings_exists is True
        assert _snapshot(isolated_env.root) == before

        missing = isolated_env.root / "missing.toml"
        overview.select_settings_path(missing)
        _wait_idle(qtbot, window)
        assert window.session.settings_path == missing.absolute()
        assert overview.settings_status_label.text() == tr(
            "overview.settings.invalid", language="ru"
        )
        assert (
            tr(
                "issue.settings_missing",
                language="ru",
                detail=f"Settings file not found: {missing.absolute()}",
            )
            in overview.issues_label.text()
        )
        assert not missing.exists()
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert settings_file.exists()
    assert _snapshot(isolated_env.root) == before


def test_corrupt_toml_shows_error_and_changes_no_files(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    settings_file = isolated_env.paths.settings_file
    _write(settings_file, "[broken\n")
    status_calls: list[str] = []

    def status(self: Any, *, task_name: str) -> ScheduleResult:
        status_calls.append(task_name)
        return ScheduleResult(True, "test", "status", "unexpected", installed=False)

    monkeypatch.setattr(Scheduler, "status", status)
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert overview.settings_status_label.text() == tr(
            "overview.settings.invalid", language="ru"
        )
        assert overview.cache_label.text() == tr("overview.unknown", language="ru")
        assert overview.schedule_label.text() == tr("overview.unknown", language="ru")
        assert status_calls == []
        assert "Ошибка TOML" in overview.issues_label.text()
        assert overview.config_status_label.text() == tr("overview.valid", language="ru")
        assert overview.state_label.text() == tr(
            "overview.state.completed_with_errors", language="ru"
        )
        assert settings_file.read_text(encoding="utf-8") == "[broken\n"
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_corrupt_jsonc_shows_error_without_recovery_or_writes(
    isolated_env: Any, qtbot: Any
) -> None:
    target = _global_config(isolated_env)
    _write(target, '{"providers": {')
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert window.session.selected_target == target.absolute()
        assert overview.config_status_label.text() == tr("overview.invalid", language="ru")
        assert tr("overview.legacy.none", language="ru") not in overview.legacy_label.text()
        assert overview.legacy_label.text() == tr("overview.unknown", language="ru")
        assert overview.models_label.text() == tr("overview.unknown", language="ru")
        assert "Ошибка конфигурации OpenCode" in overview.issues_label.text()
        assert "Invalid JSONC" in overview.issues_label.text()
        assert overview.state_label.text() == tr(
            "overview.state.completed_with_errors", language="ru"
        )
        assert target.read_text(encoding="utf-8") == '{"providers": {'
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_unknown_cache_state_is_shown(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)

    def broken_stats(self: Any) -> dict[str, Any]:
        raise OSError("cache unreadable")

    monkeypatch.setattr(ApiCache, "stats", broken_stats)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert overview.cache_label.text() == tr("overview.unknown", language="ru")
        assert (
            tr(
                "issue.cache_stats_error",
                language="ru",
                detail="Cannot read API cache statistics: cache unreadable",
            )
            in overview.issues_label.text()
        )
        assert overview.state_label.text() == tr("overview.state.ready", language="ru")
    finally:
        window.close()


def test_unknown_schedule_state_from_none_and_error(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)

    def status_none(self: Any, *, task_name: str) -> ScheduleResult:
        return ScheduleResult(True, "test", "status", "unreadable", installed=None)

    monkeypatch.setattr(Scheduler, "status", status_none)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        assert overview.schedule_label.text() == tr(
            "overview.schedule.unknown",
            language="ru",
            task="OpenCodeProviderSync",
        )
        assert overview.state_label.text() == tr("overview.state.ready", language="ru")
    finally:
        window.close()

    def status_error(self: Any, *, task_name: str) -> ScheduleResult:
        raise SchedulerError("scheduler unavailable")

    monkeypatch.setattr(Scheduler, "status", status_error)
    window2 = _make_window(qtbot, isolated_env)
    try:
        overview2 = _overview(window2)
        assert overview2.schedule_label.text() == tr(
            "overview.schedule.unknown",
            language="ru",
            task="OpenCodeProviderSync",
        )
        assert (
            tr(
                "issue.schedule_error",
                language="ru",
                detail="scheduler unavailable",
            )
            in overview2.issues_label.text()
        )
        assert overview2.state_label.text() == tr("overview.state.ready", language="ru")
    finally:
        window2.close()


def test_target_change_during_background_check_ignores_stale_result(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_a = _global_config(isolated_env)
    _write_config(target_a, legacy=False)
    target_b = isolated_env.project / "other.jsonc"
    _write_config(target_b, legacy=True)
    before = _snapshot(isolated_env.root)
    real_inspect = overview_module.inspect_target
    started_a = threading.Event()
    release_a = threading.Event()
    calls: list[str] = []

    def slow_inspect(target: Path, settings: Any, paths: Any) -> TargetInfo:
        resolved = Path(target).resolve()
        if resolved == target_a.resolve():
            calls.append("A")
            started_a.set()
            assert release_a.wait(10)
        else:
            calls.append("B")
        return real_inspect(target, settings, paths)

    monkeypatch.setattr(overview_module, "inspect_target", slow_inspect)
    session = Session(
        paths=isolated_env.paths,
        settings_path=isolated_env.paths.settings_file,
        language="ru",
        auto_discover=True,
    )
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    try:
        overview = _overview(window)
        assert started_a.wait(10)
        assert overview.is_loading
        assert overview.snapshot is None
        overview.select_target_path(target_b)
        assert window.session.selected_target == target_b.absolute()
        assert window.session.selected_source == "command line --config"
        assert window.session.generation == 1
        assert overview.snapshot is None
        assert overview.target_path_label.text() == str(target_b.absolute())
        release_a.set()
        _wait_idle(qtbot, window)
        assert calls == ["A", "B"]
        assert overview.snapshot is not None
        assert overview.snapshot.selected_target == target_b.absolute()
        assert overview.snapshot.target_info is not None
        assert overview.snapshot.target_info.path == target_b.absolute()
        assert overview.target_path_label.text() == str(target_b.absolute())
        assert overview.config_status_label.text() == tr("overview.valid", language="ru")
        assert "legacy/model" in overview.legacy_label.text()
        assert str(target_b.absolute()) in window.target_label.text()
        assert _snapshot(isolated_env.root) == before
    finally:
        release_a.set()
        _wait_idle(qtbot, window)
        window.close()


def test_stale_result_is_ignored_after_generation_change_without_new_job(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    real_inspect = overview_module.inspect_target
    started = threading.Event()
    release = threading.Event()

    def slow_inspect(target_path: Path, settings: Any, paths: Any) -> TargetInfo:
        started.set()
        assert release.wait(10)
        return real_inspect(target_path, settings, paths)

    monkeypatch.setattr(overview_module, "inspect_target", slow_inspect)
    session = Session(
        paths=isolated_env.paths,
        settings_path=isolated_env.paths.settings_file,
        language="ru",
    )
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    try:
        overview = _overview(window)
        assert started.wait(10)
        window.session.generation += 1
        release.set()
        _wait_idle(qtbot, window)
        assert overview.snapshot is None
        assert window.session.selected_target is None
        assert overview.state_label.text() == tr("overview.state.empty", language="ru")
    finally:
        release.set()
        window.close()


def test_launch_from_working_directory_outside_checkout_ignores_project_config(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher_dir = isolated_env.root / "outside" / "launcher"
    launcher_dir.mkdir(parents=True)
    cwd_config = launcher_dir / "opencode.jsonc"
    _write_config(cwd_config)
    monkeypatch.chdir(launcher_dir)
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    try:
        overview = _overview(window)
        expected = _default_new_config(isolated_env)
        assert window.session.selected_target == expected
        assert window.session.selected_target != cwd_config.absolute()
        assert window.session.selected_source == "default new global config"
        assert overview.target_source_label.text() == tr(
            "overview.source.default_new", language="ru"
        )
        assert str(cwd_config) not in overview.target_path_label.text()
        assert not expected.exists()
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()


def test_recheck_cancel_and_close_leave_temporary_profile_unchanged(
    isolated_env: Any, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    before = _snapshot(isolated_env.root)
    window = _make_window(qtbot, isolated_env)
    real_inspect = overview_module.inspect_target
    started = threading.Event()
    release = threading.Event()

    def slow_inspect(target_path: Path, settings: Any, paths: Any) -> TargetInfo:
        started.set()
        assert release.wait(10)
        return real_inspect(target_path, settings, paths)

    monkeypatch.setattr(overview_module, "inspect_target", slow_inspect)
    try:
        overview = _overview(window)
        overview.refresh_button.click()
        assert started.wait(10)
        assert overview.is_loading
        assert window.cancel_button.isVisible()
        window.cancel_button.click()
        assert window.status_label.text() == tr("status.cancelling", language="ru")
        release.set()
        _wait_idle(qtbot, window)
        assert overview.state_label.text() == tr("overview.state.cancelled", language="ru")
        assert overview.snapshot is None
        assert _snapshot(isolated_env.root) == before
        window.close()
        assert not window.isVisible()
    finally:
        release.set()
        window.close()
    assert _snapshot(isolated_env.root) == before


def test_retranslate_updates_overview_strings_in_both_languages(
    isolated_env: Any, qtbot: Any
) -> None:
    target = _global_config(isolated_env)
    _write_config(target)
    window = _make_window(qtbot, isolated_env, language="ru")
    try:
        overview = _overview(window)
        before = _snapshot(isolated_env.root)
        window.session.language = "en"
        window.retranslate()
        assert overview.choose_target_button.text() == tr("action.choose_target", language="en")
        assert overview.choose_settings_button.text() == tr("action.choose_settings", language="en")
        assert overview.refresh_button.text() == tr("action.refresh_check", language="en")
        assert overview.target_source_label.text() == tr("overview.source.only", language="en")
        assert overview.state_label.text() == tr("overview.state.ready", language="en")
        assert "Overview" in window.navigation.item(0).text()
        assert _snapshot(isolated_env.root) == before
    finally:
        window.close()
