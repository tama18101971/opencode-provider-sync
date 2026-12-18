"""Overview page: read-only discovery, target inspection and runtime status (S13)."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..discovery import ConfigCandidate, DiscoveryResult, choose_write_target, discover_configs
from ..errors import DiscoveryError, OperationCancelled, SettingsError, ToolError
from ..logging_utils import safe_display_text
from ..paths import AppPaths, normalize_target_path
from ..scheduler import Scheduler
from ..services import Issue, TargetInfo, inspect_target
from ..settings import Settings, load_settings
from ..sync import CancelFn, Progress, ProgressFn
from .i18n import tr

if TYPE_CHECKING:
    from .window import MainWindow, Session


@dataclass(frozen=True)
class OverviewRequest:
    """Immutable inputs captured on the GUI thread for one background check."""

    generation: int
    paths: AppPaths
    settings_path: Path
    settings_explicit: bool
    selected_target: Path | None
    selected_source: str | None
    preserve_explicit_target: bool


@dataclass(frozen=True)
class ScheduleStatus:
    """Safe schedule state shown on the overview page."""

    status: str  # installed | not_installed | unknown
    task_name: str | None = None
    detail: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class OverviewSnapshot:
    """Read-only overview result produced by the background worker."""

    generation: int
    settings_path: Path
    settings_exists: bool
    settings_valid: bool
    settings_error: str | None
    selected_target: Path | None
    selected_source: str | None
    saved_target: str | None
    selection_required: tuple[ConfigCandidate, ...] = ()
    proposed_target: Path | None = None
    proposed_source: str | None = None
    selection_cancelled: bool = False
    selection_error: str | None = None
    target_info: TargetInfo | None = None
    schedule: ScheduleStatus | None = None
    cache_enabled: bool | None = None
    issues: tuple[Issue, ...] = ()


@dataclass(frozen=True)
class _LoadedSettings:
    settings: Settings
    exists: bool
    valid: bool
    error: Issue | None = None


@dataclass(frozen=True)
class _TargetSelection:
    target: Path | None = None
    source: str | None = None
    candidates: tuple[ConfigCandidate, ...] = ()
    proposed_target: Path | None = None
    proposed_source: str | None = None
    error: Issue | None = None


def _safe_message(exc: BaseException) -> str:
    text = safe_display_text(str(exc))
    return text or exc.__class__.__name__


def _discovery_environment() -> dict[str, str]:
    env = dict(os.environ)
    # The GUI has no project context on first launch: never treat an arbitrary
    # shortcut/working directory as a project or user configuration directory.
    env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
    return env


def _discovery_cwd() -> Path:
    try:
        return Path.home()
    except RuntimeError:  # pragma: no cover - unknown user home
        return Path(".")


def _is_explicit_target(target: Path | None, source: str | None) -> bool:
    if target is None:
        return False
    return source is None or source == "command line --config"


def _is_system_target(discovery: DiscoveryResult, path: Path) -> bool:
    normalized = normalize_target_path(path)
    return any(
        normalize_target_path(system_path) == normalized for system_path in discovery.system_paths
    )


def _selection_issue(exc: BaseException) -> Issue:
    message = _safe_message(exc)
    code = "target_directory" if "directory" in message.lower() else "selection_error"
    return Issue(code=code, severity="error", message=message, field="target")


def _system_issue(path: Path) -> Issue:
    return Issue(
        code="system_target",
        severity="error",
        message=str(path),
        field="target",
    )


def _saved_target_exists_outside(
    discovery: DiscoveryResult,
    writable: tuple[ConfigCandidate, ...],
) -> bool:
    saved = discovery.saved_target
    if not saved:
        return False
    saved_path = Path(saved).expanduser()
    if not saved_path.is_absolute():
        saved_path = discovery.cwd / saved_path
    saved_path = saved_path.absolute()
    if not saved_path.is_file():
        return False
    if _is_system_target(discovery, saved_path):
        return False
    normalized = normalize_target_path(saved_path)
    return not any(normalize_target_path(candidate.path) == normalized for candidate in writable)


def _select_target(discovery: DiscoveryResult, request: OverviewRequest) -> _TargetSelection:
    writable = tuple(
        candidate
        for candidate in discovery.writable
        if not _is_system_target(discovery, candidate.path)
    )
    if request.preserve_explicit_target and request.selected_target is not None:
        path = request.selected_target
        if _is_system_target(discovery, path):
            return _TargetSelection(error=_system_issue(path))
        try:
            target, source = choose_write_target(
                discovery,
                cli_config=str(path),
                interactive=False,
                allow_prompt=False,
            )
        except DiscoveryError as exc:
            return _TargetSelection(error=_selection_issue(exc))
        if _is_system_target(discovery, target):
            return _TargetSelection(error=_system_issue(target))
        return _TargetSelection(target=target, source=source)

    try:
        proposed, proposed_source = choose_write_target(
            discovery,
            interactive=False,
            allow_prompt=False,
        )
    except DiscoveryError as exc:
        issue = _selection_issue(exc)
        if issue.code == "target_directory":
            return _TargetSelection(error=issue)
        if writable:
            return _TargetSelection(candidates=writable)
        return _TargetSelection(error=issue)
    except ToolError as exc:
        return _TargetSelection(error=_selection_issue(exc))

    if _is_system_target(discovery, proposed):
        if writable:
            return _TargetSelection(candidates=writable)
        return _TargetSelection(error=_system_issue(proposed))

    if len(writable) > 1 or (writable and _saved_target_exists_outside(discovery, writable)):
        # Multiple targets are always ambiguous in the GUI even when the CLI
        # rules provide a saved/environment proposal: ask for explicit choice.
        return _TargetSelection(
            candidates=writable,
            proposed_target=proposed,
            proposed_source=proposed_source,
        )
    return _TargetSelection(target=proposed, source=proposed_source)


def _load_overview_settings(request: OverviewRequest) -> _LoadedSettings:
    path = request.settings_path
    exists = path.exists()
    if not exists and not request.settings_explicit:
        return _LoadedSettings(Settings(), exists=False, valid=True, error=None)
    try:
        settings = load_settings(
            path,
            paths=request.paths,
            explicit=request.settings_explicit,
        )
    except SettingsError as exc:
        message = _safe_message(exc)
        code = "settings_missing" if "not found" in message.lower() else "settings_invalid"
        issue = Issue(code=code, severity="error", message=message, field="settings")
        return _LoadedSettings(Settings(), exists=exists, valid=False, error=issue)
    return _LoadedSettings(settings, exists=True, valid=True, error=None)


def _add_discovery_notices(discovery: DiscoveryResult, issues: list[Issue]) -> None:
    for note in discovery.notes:
        if "Project configuration discovery is disabled" in note:
            issues.append(
                Issue(
                    code="discovery_project_disabled",
                    severity="info",
                    message=note,
                    field="discovery",
                )
            )
        elif "OPENCODE_CONFIG_CONTENT" in note:
            issues.append(
                Issue(
                    code="inline_config_content",
                    severity="info",
                    message=note,
                    field="discovery",
                )
            )
        elif "OPENCODE_CLI_CONFIG_CONTENT" in note:
            issues.append(
                Issue(
                    code="inline_config_cli",
                    severity="info",
                    message=note,
                    field="discovery",
                )
            )
        elif "inline config is read-only" in note:
            issues.append(
                Issue(
                    code="inline_config_content",
                    severity="info",
                    message=note,
                    field="discovery",
                )
            )
        else:
            issues.append(
                Issue(
                    code="discovery_note",
                    severity="warning",
                    message=note,
                    field="discovery",
                )
            )
    for candidate in discovery.candidates:
        if candidate.kind == "system":
            issues.append(
                Issue(
                    code="system_config_read_only",
                    severity="info",
                    message=str(candidate.path),
                    field="target",
                )
            )


def build_overview_snapshot(
    request: OverviewRequest,
    progress: ProgressFn | None = None,
    cancelled: CancelFn | None = None,
) -> OverviewSnapshot:
    """Discover, inspect and summarise one target without writing any file."""
    total = 4

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise OperationCancelled("Overview check cancelled")

    def emit(phase: str, completed: int) -> None:
        if progress is not None:
            progress(Progress(phase=phase, completed=completed, total=total))

    issues: list[Issue] = []
    check_cancel()
    emit("discover", 0)

    discovery: DiscoveryResult | None = None
    selection = _TargetSelection()
    try:
        discovery = discover_configs(
            cwd=_discovery_cwd(),
            env=_discovery_environment(),
            paths=request.paths,
        )
    except Exception as exc:
        message = _safe_message(exc)
        issue = Issue(
            code="discovery_error",
            severity="error",
            message=message,
            field="discovery",
        )
        issues.append(issue)
        selection = _TargetSelection(error=issue)
    else:
        selection = _select_target(discovery, request)
        if selection.error is not None:
            issues.append(selection.error)
        _add_discovery_notices(discovery, issues)

    check_cancel()
    emit("settings", 1)
    loaded_settings = _load_overview_settings(request)
    if loaded_settings.error is not None:
        issues.append(loaded_settings.error)

    check_cancel()
    emit("inspect", 2)
    target_info: TargetInfo | None = None
    if selection.target is not None and not selection.candidates:
        inspect_settings = loaded_settings.settings if loaded_settings.valid else Settings()
        try:
            target_info = inspect_target(selection.target, inspect_settings, request.paths)
        except Exception as exc:
            message = _safe_message(exc)
            issues.append(
                Issue(
                    code="inspect_error",
                    severity="error",
                    message=message,
                    field="configuration",
                )
            )
        else:
            issues.extend(target_info.issues)

    check_cancel()
    emit("schedule", 3)
    schedule: ScheduleStatus
    if loaded_settings.valid:
        task_name = loaded_settings.settings.schedule.task_name
        try:
            result = Scheduler(paths=request.paths).status(task_name=task_name)
        except Exception as exc:
            message = _safe_message(exc)
            schedule = ScheduleStatus(status="unknown", task_name=task_name, error=message)
            issues.append(
                Issue(
                    code="schedule_error",
                    severity="warning",
                    message=message,
                    field="schedule",
                )
            )
        else:
            if result.installed is True:
                state = "installed"
            elif result.installed is False:
                state = "not_installed"
            else:
                state = "unknown"
            schedule = ScheduleStatus(
                status=state,
                task_name=task_name,
                detail=result.detail,
            )
    else:
        schedule = ScheduleStatus(status="unknown", task_name=None)

    check_cancel()
    emit("done", 4)

    return OverviewSnapshot(
        generation=request.generation,
        settings_path=request.settings_path,
        settings_exists=loaded_settings.exists,
        settings_valid=loaded_settings.valid,
        settings_error=(
            loaded_settings.error.message if loaded_settings.error is not None else None
        ),
        selected_target=selection.target,
        selected_source=selection.source,
        saved_target=discovery.saved_target if discovery is not None else None,
        selection_required=selection.candidates,
        proposed_target=selection.proposed_target,
        proposed_source=selection.proposed_source,
        selection_error=selection.error.message if selection.error is not None else None,
        target_info=target_info,
        schedule=schedule,
        cache_enabled=(loaded_settings.settings.cache.enabled if loaded_settings.valid else None),
        issues=tuple(issues),
    )


class OverviewPage(QWidget):
    """Start page showing target discovery, validation, cache, ownership and schedule."""

    def __init__(self, session: Session, host: MainWindow) -> None:
        super().__init__()
        self.session = session
        self._host = host
        self.setObjectName("page_overview")
        self.snapshot: OverviewSnapshot | None = None
        self._initial_started = False
        self._action_error: Issue | None = None
        self._loading = False
        self._state_kind = "empty"
        self._state_detail: str | None = None
        self._desired_generation: int | None = None
        self._active_generation: int | None = None
        self._captions: dict[str, QLabel] = {}
        self._group_titles: dict[str, tuple[QGroupBox, str]] = {}
        self._build_ui()
        self._connect_host()
        self.retranslate()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        actions = QHBoxLayout()
        self.choose_target_button = QPushButton(self)
        self.choose_target_button.setObjectName("overviewChooseTargetButton")
        self.choose_settings_button = QPushButton(self)
        self.choose_settings_button.setObjectName("overviewChooseSettingsButton")
        self.refresh_button = QPushButton(self)
        self.refresh_button.setObjectName("overviewRefreshButton")
        actions.addWidget(self.choose_target_button)
        actions.addWidget(self.choose_settings_button)
        actions.addWidget(self.refresh_button)
        actions.addStretch(1)
        root.addLayout(actions)

        self.state_label = QLabel(self)
        self.state_label.setObjectName("overviewStateLabel")
        self.state_label.setWordWrap(True)
        root.addWidget(self.state_label)

        scroll = QScrollArea(self)
        scroll.setObjectName("overviewScrollArea")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget(scroll)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(6)

        _, target_form = self._add_group(content_layout, "target", "overview.group.target")
        self.target_path_label = self._add_field(
            target_form, "target_path", "overviewTargetPathLabel"
        )
        self.target_source_label = self._add_field(
            target_form, "target_source", "overviewTargetSourceLabel"
        )
        self.saved_target_label = self._add_field(
            target_form, "saved_target", "overviewSavedTargetLabel"
        )
        self.config_status_label = self._add_field(
            target_form, "config_status", "overviewConfigStatusLabel"
        )
        self.legacy_label = self._add_field(target_form, "legacy", "overviewLegacyLabel")

        _, settings_form = self._add_group(content_layout, "settings", "overview.group.settings")
        self.settings_path_label = self._add_field(
            settings_form, "settings_path", "overviewSettingsPathLabel"
        )
        self.settings_status_label = self._add_field(
            settings_form, "settings_status", "overviewSettingsStatusLabel"
        )

        _, models_form = self._add_group(content_layout, "models", "overview.group.models")
        self.models_label = self._add_field(models_form, "models", "overviewModelsLabel")
        self.variants_label = self._add_field(models_form, "variants", "overviewVariantsLabel")
        self.ownership_label = self._add_field(models_form, "ownership", "overviewOwnershipLabel")
        self.ownership_updated_label = self._add_field(
            models_form, "ownership_updated", "overviewOwnershipUpdatedLabel"
        )

        _, runtime_form = self._add_group(content_layout, "runtime", "overview.group.runtime")
        self.cache_label = self._add_field(runtime_form, "cache", "overviewCacheLabel")
        self.schedule_label = self._add_field(runtime_form, "schedule", "overviewScheduleLabel")

        issues_group = QGroupBox(content)
        issues_group.setObjectName("overviewIssuesGroup")
        self._group_titles["issues"] = (issues_group, "overview.group.issues")
        issues_layout = QVBoxLayout(issues_group)
        self.issues_label = QLabel(issues_group)
        self.issues_label.setObjectName("overviewIssuesLabel")
        self.issues_label.setWordWrap(True)
        self.issues_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        issues_layout.addWidget(self.issues_label)
        content_layout.addWidget(issues_group)
        content_layout.addStretch(1)

        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        self.choose_target_button.clicked.connect(self._on_choose_target_clicked)
        self.choose_settings_button.clicked.connect(self._on_choose_settings_clicked)
        self.refresh_button.clicked.connect(self.request_refresh)

    def _add_group(
        self, layout: QVBoxLayout, key: str, title_key: str
    ) -> tuple[QGroupBox, QFormLayout]:
        group = QGroupBox(self)
        group.setObjectName(f"overviewGroup_{key}")
        self._group_titles[key] = (group, title_key)
        form = QFormLayout(group)
        form.setContentsMargins(8, 8, 8, 8)
        form.setSpacing(4)
        layout.addWidget(group)
        return group, form

    def _add_field(self, form: QFormLayout, name: str, object_name: str) -> QLabel:
        caption = QLabel(self)
        caption.setObjectName(f"overview{name.title().replace('_', '')}Caption")
        self._captions[name] = caption
        value = QLabel(self)
        value.setObjectName(object_name)
        value.setWordWrap(True)
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow(caption, value)
        return value

    def _connect_host(self) -> None:
        self._host.job_started.connect(self._on_job_started)
        self._host.job_completed.connect(self._on_job_completed)
        self._host.job_failed.connect(self._on_job_failed)
        self._host.job_finished.connect(self._on_job_finished)

    # ------------------------------------------------------------ lifecycle
    @property
    def is_loading(self) -> bool:
        return self._loading

    def ensure_initial_inspection(self) -> None:
        if self._initial_started:
            return
        self._initial_started = True
        if self.session.auto_discover:
            self._start_inspection()

    def request_refresh(self) -> None:
        self._action_error = None
        self.session.generation += 1
        self._start_inspection()

    def select_target_path(self, path: str | Path) -> None:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = candidate.absolute()
        try:
            discovery = discover_configs(
                cwd=_discovery_cwd(),
                env=_discovery_environment(),
                paths=self.session.paths,
            )
            if _is_system_target(discovery, candidate):
                self._set_action_error(_system_issue(candidate))
                return
            target, source = choose_write_target(
                discovery,
                cli_config=str(candidate),
                interactive=False,
                allow_prompt=False,
            )
        except (DiscoveryError, ToolError) as exc:
            self._set_action_error(_selection_issue(exc))
            return
        except Exception as exc:  # pragma: no cover - defensive path boundary
            self._set_action_error(_selection_issue(exc))
            return
        if _is_system_target(discovery, target):
            self._set_action_error(_system_issue(target))
            return
        self._action_error = None
        self.session.generation += 1
        self.session.selected_target = target
        self.session.selected_source = source
        self._host.update_target_label()
        self._start_inspection()

    def select_settings_path(self, path: str | Path) -> None:
        raw = str(path).strip()
        if not raw:
            return
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = candidate.absolute()
        self._action_error = None
        self.session.generation += 1
        self.session.settings_path = candidate
        self.session.settings_explicit = True
        self._start_inspection()

    def _start_inspection(self) -> None:
        self.snapshot = None
        self._loading = True
        self._state_kind = "loading"
        self._state_detail = None
        self._action_error = None
        self._active_generation = None
        self._desired_generation = self.session.generation
        self._render()
        request = OverviewRequest(
            generation=self.session.generation,
            paths=self.session.paths,
            settings_path=self.session.settings_path or self.session.paths.settings_file,
            settings_explicit=self.session.settings_explicit,
            selected_target=self.session.selected_target,
            selected_source=self.session.selected_source,
            preserve_explicit_target=_is_explicit_target(
                self.session.selected_target, self.session.selected_source
            ),
        )

        def work(progress: ProgressFn, cancelled: CancelFn) -> object:
            return build_overview_snapshot(
                request,
                progress=progress,
                cancelled=cancelled,
            )

        self._host.start_job("overview", request.generation, work)

    # ------------------------------------------------------------ job events
    def _on_job_started(self, kind: str, generation: int) -> None:
        if kind == "overview" and generation == self._desired_generation:
            self._active_generation = generation
            self._loading = True
            self._state_kind = "loading"
            self._render()

    def _on_job_completed(self, result: object) -> None:
        if not isinstance(result, OverviewSnapshot):
            return
        if result.generation != self.session.generation:
            return
        if result.generation != self._desired_generation:
            return
        self._loading = False
        self._active_generation = None
        self._apply_snapshot(result)
        self._render()
        if result.selection_required and not result.selection_cancelled:
            self._prompt_for_target(result)

    def _on_job_failed(self, error: object) -> None:
        generation = self._active_generation
        if generation is None or generation != self.session.generation:
            return
        self._active_generation = None
        self._loading = False
        self.snapshot = None
        if isinstance(error, OperationCancelled):
            self._state_kind = "cancelled"
            self._state_detail = None
        else:
            self._state_kind = "error"
            self._state_detail = (
                safe_display_text(str(error)) or error.__class__.__name__
                if isinstance(error, BaseException)
                else str(error)
            )
        self._render()

    def _on_job_finished(self, generation: int) -> None:
        if generation != self._active_generation:
            return
        self._active_generation = None
        self._loading = False
        if self._state_kind == "loading":
            self._state_kind = "empty"
        self._render()

    def _apply_snapshot(self, snapshot: OverviewSnapshot) -> None:
        self.snapshot = snapshot
        if snapshot.selection_required and not snapshot.selection_cancelled:
            if self.session.selected_source != "command line --config":
                self.session.selected_target = None
                self.session.selected_source = None
                self._host.update_target_label()
        elif snapshot.selected_target is not None and snapshot.selection_error is None:
            self.session.selected_target = snapshot.selected_target
            self.session.selected_source = snapshot.selected_source
            self._host.update_target_label()

        if snapshot.selection_cancelled:
            self._state_kind = "selection_cancelled"
        elif snapshot.selection_required:
            self._state_kind = "selection_required"
        elif any(issue.severity == "error" for issue in snapshot.issues):
            self._state_kind = "completed_with_errors"
        else:
            self._state_kind = "ready"
        self._state_detail = None

    def _set_action_error(self, issue: Issue) -> None:
        self._action_error = issue
        self._state_kind = "action_error"
        self._state_detail = issue.message
        self._render()

    # -------------------------------------------------------------- dialogs
    def _dialog_start_dir(self) -> str:
        if self.session.selected_target is not None:
            parent = self.session.selected_target.parent
            if parent.is_dir():
                return str(parent)
        if self.session.settings_path is not None:
            parent = self.session.settings_path.parent
            if parent.is_dir():
                return str(parent)
        return str(_discovery_cwd())

    def _on_choose_target_clicked(self) -> None:
        language = self.session.language
        filename, _selected_filter = QFileDialog.getOpenFileName(
            self,
            tr("dialog.choose_target.title", language=language),
            self._dialog_start_dir(),
            tr("dialog.choose_target.filter", language=language),
        )
        if filename:
            self.select_target_path(filename)

    def _on_choose_settings_clicked(self) -> None:
        language = self.session.language
        start_dir = self._dialog_start_dir()
        if self.session.settings_path is not None and self.session.settings_path.parent.is_dir():
            start_dir = str(self.session.settings_path.parent)
        filename, _selected_filter = QFileDialog.getOpenFileName(
            self,
            tr("dialog.choose_settings.title", language=language),
            start_dir,
            tr("dialog.choose_settings.filter", language=language),
        )
        if filename:
            self.select_settings_path(filename)

    def choose_target_from_dialog(
        self,
        candidates: Sequence[ConfigCandidate],
        proposed_target: Path | None,
        proposed_source: str | None,
        saved_target: str | None,
    ) -> Path | None:
        language = self.session.language
        dialog = QDialog(self)
        dialog.setObjectName("overviewTargetDialog")
        dialog.setWindowTitle(tr("dialog.select_target.title", language=language))
        layout = QVBoxLayout(dialog)
        prompt = QLabel(tr("dialog.select_target.prompt", language=language), dialog)
        prompt.setWordWrap(True)
        layout.addWidget(prompt)
        if saved_target:
            saved_label = QLabel(
                tr("dialog.select_target.saved", language=language, path=saved_target),
                dialog,
            )
            saved_label.setWordWrap(True)
            layout.addWidget(saved_label)

        list_widget = QListWidget(dialog)
        list_widget.setObjectName("overviewTargetChoiceList")
        seen: set[str] = set()
        proposed_key = (
            normalize_target_path(proposed_target) if proposed_target is not None else None
        )
        proposed_row = -1
        for candidate in candidates:
            key = normalize_target_path(candidate.path)
            if key in seen:
                continue
            seen.add(key)
            source_text = self._format_candidate_source(candidate, language)
            item = QListWidgetItem(f"{candidate.path}  [{source_text}]")
            item.setData(Qt.ItemDataRole.UserRole, str(candidate.path))
            list_widget.addItem(item)
            if proposed_key is not None and key == proposed_key:
                proposed_row = list_widget.count() - 1
        if proposed_target is not None and proposed_key is not None and proposed_key not in seen:
            seen.add(proposed_key)
            source_text = self._format_source(proposed_source or "saved target", language)
            item = QListWidgetItem(f"{proposed_target}  [{source_text}]")
            item.setData(Qt.ItemDataRole.UserRole, str(proposed_target))
            list_widget.addItem(item)
            proposed_row = list_widget.count() - 1
        if proposed_row >= 0:
            list_widget.setCurrentRow(proposed_row)
        else:
            list_widget.setCurrentRow(-1)
        layout.addWidget(list_widget, 1)

        buttons = QHBoxLayout()
        manual_button = QPushButton(tr("dialog.select_target.manual", language=language), dialog)
        manual_button.setObjectName("overviewTargetDialogManualButton")
        ok_button = QPushButton(tr("dialog.select_target.ok", language=language), dialog)
        ok_button.setObjectName("overviewTargetDialogOkButton")
        cancel_button = QPushButton(tr("dialog.select_target.cancel", language=language), dialog)
        cancel_button.setObjectName("overviewTargetDialogCancelButton")
        ok_button.setEnabled(list_widget.currentRow() >= 0)
        list_widget.currentRowChanged.connect(lambda row: ok_button.setEnabled(row >= 0))
        buttons.addWidget(manual_button)
        buttons.addStretch(1)
        buttons.addWidget(ok_button)
        buttons.addWidget(cancel_button)
        layout.addLayout(buttons)

        chosen: list[Path] = []

        def choose_manual() -> None:
            filename, _selected_filter = QFileDialog.getOpenFileName(
                dialog,
                tr("dialog.choose_target.title", language=language),
                self._dialog_start_dir(),
                tr("dialog.choose_target.filter", language=language),
            )
            if filename:
                chosen.append(Path(filename))
                dialog.accept()

        def accept_selected() -> None:
            item = list_widget.currentItem()
            if item is not None:
                chosen.append(Path(str(item.data(Qt.ItemDataRole.UserRole))))
                dialog.accept()

        manual_button.clicked.connect(choose_manual)
        ok_button.clicked.connect(accept_selected)
        cancel_button.clicked.connect(dialog.reject)

        if dialog.exec() == QDialog.DialogCode.Accepted and chosen:
            return chosen[0]
        return None

    def _prompt_for_target(self, snapshot: OverviewSnapshot) -> None:
        chosen = self.choose_target_from_dialog(
            snapshot.selection_required,
            snapshot.proposed_target,
            snapshot.proposed_source,
            snapshot.saved_target,
        )
        if chosen is None:
            self.snapshot = replace(
                snapshot,
                selection_required=(),
                proposed_target=None,
                proposed_source=None,
                selection_cancelled=True,
            )
            self._state_kind = "selection_cancelled"
            self._state_detail = None
            self._render()
            return
        self.select_target_path(chosen)

    # ------------------------------------------------------------ rendering
    def retranslate(self) -> None:
        language = self.session.language
        self.setAccessibleName(tr("overview.accessible", language=language))
        self.choose_target_button.setText(tr("action.choose_target", language=language))
        self.choose_target_button.setAccessibleName(tr("action.choose_target", language=language))
        self.choose_settings_button.setText(tr("action.choose_settings", language=language))
        self.choose_settings_button.setAccessibleName(
            tr("action.choose_settings", language=language)
        )
        self.refresh_button.setText(tr("action.refresh_check", language=language))
        self.refresh_button.setAccessibleName(tr("action.refresh_check", language=language))
        for name, caption in self._captions.items():
            caption.setText(tr(f"overview.field.{name}", language=language))
        for group, title_key in self._group_titles.values():
            group.setTitle(tr(title_key, language=language))
        self._render()

    def _format_candidate_source(self, candidate: ConfigCandidate, language: str) -> str:
        if candidate.kind == "global":
            return tr(
                "overview.source.global",
                language=language,
                directory=str(candidate.path.parent),
            )
        if candidate.kind == "project":
            return tr(
                "overview.source.project",
                language=language,
                directory=str(candidate.path.parent),
            )
        if candidate.kind == "env-file":
            return tr("overview.source.env", language=language)
        return self._format_source(candidate.source, language)

    def _format_source(self, source: str | None, language: str) -> str:
        if not source:
            return tr("overview.unknown", language=language)
        if source == "command line --config":
            return tr("overview.source.manual", language=language)
        if source == "saved target":
            return tr("overview.source.saved", language=language)
        if source == "saved target (new file)":
            return tr("overview.source.saved_new", language=language)
        if source.startswith("only discovered writable config"):
            return tr("overview.source.only", language=language)
        if source == "default new global config":
            return tr("overview.source.default_new", language=language)
        if source == "tool settings config_path":
            return tr("overview.source.settings_config", language=language)
        if source.startswith("OPENCODE_CONFIG environment variable"):
            return tr("overview.source.env", language=language)
        return source

    def _format_issue(self, issue: Issue, language: str) -> str:
        code = issue.code
        message = issue.message
        if code == "settings_invalid":
            return tr("issue.settings_invalid", language=language, detail=message)
        if code == "settings_missing":
            return tr("issue.settings_missing", language=language, detail=message)
        if code == "config_invalid":
            return tr("issue.config_invalid", language=language, detail=message)
        if code == "config_structure":
            return tr("issue.config_structure", language=language, detail=message)
        if code == "state_warning":
            return tr("issue.state_warning", language=language, detail=message)
        if code == "cache_stats_error":
            return tr("issue.cache_stats_error", language=language, detail=message)
        if code == "schedule_error":
            return tr("issue.schedule_error", language=language, detail=message)
        if code == "target_directory":
            return tr("issue.target_directory", language=language, detail=message)
        if code == "system_target":
            return tr("issue.system_target", language=language, path=message)
        if code == "system_config_read_only":
            return tr("issue.system_config_read_only", language=language, path=message)
        if code == "selection_error":
            return tr("issue.selection_error", language=language, detail=message)
        if code == "inspect_error":
            return tr("issue.inspect_error", language=language, detail=message)
        if code == "discovery_error":
            return tr("issue.selection_error", language=language, detail=message)
        if code == "discovery_project_disabled":
            return tr("issue.discovery_project_disabled", language=language)
        if code == "inline_config_content":
            return tr("issue.inline_config_content", language=language)
        if code == "inline_config_cli":
            return tr("issue.inline_config_cli", language=language)
        if code == "discovery_note":
            return tr("issue.discovery_note", language=language, detail=message)
        if issue.severity == "error":
            return tr("issue.error", language=language, detail=message or code)
        if issue.severity == "warning":
            return tr("issue.warning", language=language, detail=message or code)
        return tr("issue.info", language=language, detail=message or code)

    def _render(self) -> None:
        language = self.session.language
        unknown = tr("overview.unknown", language=language)
        not_selected = tr("overview.not_selected", language=language)
        snapshot = self.snapshot
        info = snapshot.target_info if snapshot is not None else None
        target = self.session.selected_target

        self.target_path_label.setText(str(target) if target is not None else not_selected)
        if target is None:
            self.target_source_label.setText(not_selected)
        else:
            self.target_source_label.setText(
                self._format_source(self.session.selected_source, language)
            )

        if snapshot is None:
            self.saved_target_label.setText(unknown)
            self.settings_status_label.setText(unknown)
        else:
            self.saved_target_label.setText(
                snapshot.saved_target
                if snapshot.saved_target
                else tr("overview.saved_target_none", language=language)
            )
            if snapshot.settings_error is not None:
                self.settings_status_label.setText(
                    tr("overview.settings.invalid", language=language)
                )
            elif not snapshot.settings_exists and snapshot.settings_valid:
                self.settings_status_label.setText(
                    tr("overview.settings.missing_defaults", language=language)
                )
            elif snapshot.settings_valid:
                self.settings_status_label.setText(tr("overview.settings.valid", language=language))
            else:
                self.settings_status_label.setText(
                    tr("overview.settings.invalid", language=language)
                )
        self.settings_path_label.setText(str(self.session.settings_path))

        if target is None:
            self.config_status_label.setText(not_selected)
        elif snapshot is None or info is None:
            self.config_status_label.setText(unknown)
        elif not info.exists:
            self.config_status_label.setText(tr("overview.not_created", language=language))
        elif info.valid is True:
            self.config_status_label.setText(tr("overview.valid", language=language))
        elif info.valid is False:
            self.config_status_label.setText(tr("overview.invalid", language=language))
        else:
            self.config_status_label.setText(unknown)

        config_unparsed = (
            info is None
            or not info.exists
            or any(issue.code == "config_invalid" for issue in info.issues)
        )
        if snapshot is None or info is None or config_unparsed:
            self.legacy_label.setText(unknown)
            self.models_label.setText(unknown)
            self.variants_label.setText(unknown)
        else:
            v2_count = sum(1 for ref in info.model_refs if ref.origin == "v2")
            legacy_count = sum(1 for ref in info.model_refs if ref.origin == "legacy")
            reference_count = sum(1 for ref in info.model_refs if ref.origin == "reference")
            self.models_label.setText(
                tr(
                    "overview.models.counts",
                    language=language,
                    v2=v2_count,
                    legacy=legacy_count,
                    references=reference_count,
                )
            )
            self.variants_label.setText(
                tr("overview.variants.count", language=language, count=info.variant_count)
            )
            if info.legacy_models:
                self.legacy_label.setText(
                    tr(
                        "overview.legacy.found",
                        language=language,
                        count=len(info.legacy_models),
                        models=", ".join(safe_display_text(model) for model in info.legacy_models),
                    )
                )
            else:
                self.legacy_label.setText(tr("overview.legacy.none", language=language))

        if snapshot is None or info is None:
            self.ownership_label.setText(unknown)
            self.ownership_updated_label.setText(unknown)
        else:
            state_warning = any(issue.code == "state_warning" for issue in info.issues)
            if state_warning:
                self.ownership_label.setText(tr("overview.ownership.unverified", language=language))
            elif info.state_record_count > 0:
                self.ownership_label.setText(
                    tr(
                        "overview.ownership.records",
                        language=language,
                        count=info.state_record_count,
                    )
                )
            else:
                self.ownership_label.setText(tr("overview.ownership.none", language=language))
            self.ownership_updated_label.setText(
                info.state_updated_at if info.state_updated_at else unknown
            )

        cache_unknown = (
            snapshot is None
            or info is None
            or not snapshot.settings_valid
            or snapshot.cache_enabled is None
            or any(issue.code == "cache_stats_error" for issue in info.issues)
        )
        if not cache_unknown and info is not None:
            stats = info.cache_stats
            for key in ("entries", "fresh", "stale"):
                value = stats.get(key)
                if not isinstance(value, int) or isinstance(value, bool):
                    cache_unknown = True
                    break
        if cache_unknown or info is None or snapshot is None:
            self.cache_label.setText(unknown)
        else:
            stats = info.cache_stats
            key = "overview.cache.summary" if snapshot.cache_enabled else "overview.cache.disabled"
            self.cache_label.setText(
                tr(
                    key,
                    language=language,
                    entries=stats["entries"],
                    fresh=stats["fresh"],
                    stale=stats["stale"],
                )
            )

        schedule = snapshot.schedule if snapshot is not None else None
        if schedule is None:
            self.schedule_label.setText(unknown)
        elif schedule.status in ("installed", "not_installed") and schedule.task_name:
            key = (
                "overview.schedule.installed"
                if schedule.status == "installed"
                else "overview.schedule.not_installed"
            )
            self.schedule_label.setText(tr(key, language=language, task=schedule.task_name))
        elif schedule.status == "unknown" and schedule.task_name:
            self.schedule_label.setText(
                tr(
                    "overview.schedule.unknown",
                    language=language,
                    task=schedule.task_name,
                )
            )
        else:
            self.schedule_label.setText(tr("overview.schedule.unknown_no_task", language=language))

        issues = list(snapshot.issues) if snapshot is not None else []
        if self._action_error is not None:
            issues.append(self._action_error)
        if issues:
            self.issues_label.setText(
                "\n".join(f"• {self._format_issue(issue, language)}" for issue in issues)
            )
        else:
            self.issues_label.setText(tr("overview.no_issues", language=language))

        if self._loading:
            self.state_label.setText(tr("overview.state.loading", language=language))
        elif self._state_kind == "empty":
            self.state_label.setText(tr("overview.state.empty", language=language))
        elif self._state_kind == "ready":
            self.state_label.setText(tr("overview.state.ready", language=language))
        elif self._state_kind == "completed_with_errors":
            self.state_label.setText(tr("overview.state.completed_with_errors", language=language))
        elif self._state_kind == "cancelled":
            self.state_label.setText(tr("overview.state.cancelled", language=language))
        elif self._state_kind == "selection_required":
            self.state_label.setText(tr("overview.state.selection_required", language=language))
        elif self._state_kind == "selection_cancelled":
            self.state_label.setText(tr("overview.state.selection_cancelled", language=language))
        elif self._state_kind == "action_error":
            self.state_label.setText(tr("overview.state.action_error", language=language))
        else:
            self.state_label.setText(
                tr(
                    "overview.state.error",
                    language=language,
                    detail=safe_display_text(self._state_detail or unknown),
                )
            )
