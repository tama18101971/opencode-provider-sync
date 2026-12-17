from __future__ import annotations

from pathlib import Path

import pytest

from isolated_profile import SessionProfile
from opencode_provider_sync.discovery import (
    _system_config_dir,
    choose_write_target,
    discover_configs,
)
from opencode_provider_sync.errors import DiscoveryError
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.state import LastTargetStore


@pytest.fixture
def tmp_path(session_profile: SessionProfile) -> Path:
    """Keep discovery fixtures inside the active temporary profile root."""
    return session_profile.new_case_dir("discovery")


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {
        "USERPROFILE": str(tmp_path / "home"),
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "ProgramData": str(tmp_path / "programdata"),
        "OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app"),
    }
    env.update(extra)
    return env


def _write(path: Path, text: str = '{"model": "openrouter/a/b"}') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_global_config_discovery_windows_paths(tmp_path: Path) -> None:
    env = _env(tmp_path)
    global_file = tmp_path / "xdg" / "opencode" / "opencode.jsonc"
    _write(global_file)
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32")
    assert result.global_dir == (tmp_path / "xdg" / "opencode").absolute()
    assert [c.path for c in result.writable] == [global_file.absolute()]
    assert result.writable[0].kind == "global"
    assert result.default_new_path == (tmp_path / "xdg" / "opencode" / "opencode.jsonc").absolute()
    target, source = choose_write_target(result)
    assert target == global_file.absolute()
    assert "only discovered" in source


def test_project_and_dot_opencode_discovery_and_load_order(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = tmp_path / "project"
    nested = project / "packages" / "web"
    _write(project / "opencode.jsonc", '{"model": "a/b"}')
    _write(project / ".opencode" / "opencode.json", '{"model": "a/b"}')
    _write(project / "packages" / "opencode.json", '{"model": "a/b"}')
    result = discover_configs(cwd=nested, env=env, platform="win32")
    paths = [c.path for c in result.writable]
    assert paths == [
        (project / "opencode.jsonc").absolute(),
        (project / "packages" / "opencode.json").absolute(),
        (project / ".opencode" / "opencode.json").absolute(),
    ]
    assert (
        result.writable[0].precedence
        < result.writable[1].precedence
        < result.writable[2].precedence
    )
    assert all(c.kind == "project" for c in result.writable)


def test_direct_and_dot_opencode_precedence_direct_first_in_load_order(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = tmp_path / "project"
    _write(project / "opencode.json", "{}")
    _write(project / ".opencode" / "opencode.jsonc", "{}")
    result = discover_configs(cwd=project, env=env, platform="win32")
    assert [c.path.name for c in result.writable] == ["opencode.json", "opencode.jsonc"]
    assert result.writable[0].path.parent == project
    assert result.writable[1].path.parent == project / ".opencode"


def test_project_discovery_can_be_disabled(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _write(project / "opencode.jsonc", "{}")
    for flag in ("OPENCODE_DISABLE_PROJECT_CONFIG", "OPENCODE_CONFIG_PROJECT_DISABLE"):
        env = _env(tmp_path, **{flag: "1"})
        result = discover_configs(cwd=project, env=env, platform="win32")
        assert result.writable == []
        assert any("disabled" in note for note in result.notes)


def test_env_opencode_config_is_explicit_and_targeted(tmp_path: Path) -> None:
    env = _env(tmp_path)
    _write(tmp_path / "xdg" / "opencode" / "opencode.jsonc")
    explicit = tmp_path / "explicit" / "custom.jsonc"
    _write(explicit)
    env["OPENCODE_CONFIG"] = str(explicit)
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32")
    kinds = [(c.kind, c.path) for c in result.candidates]
    assert ("env-file", explicit.absolute()) in kinds
    target, source = choose_write_target(result)
    assert target == explicit.absolute()
    assert "OPENCODE_CONFIG" in source


def test_env_opencode_config_missing_is_still_selected(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit" / "new.jsonc"
    env = _env(tmp_path, OPENCODE_CONFIG=str(explicit))
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32")
    env_candidate = [c for c in result.writable if c.kind == "env-file"][0]
    assert env_candidate.exists is False
    target, source = choose_write_target(result)
    assert target == explicit.absolute()
    assert "OPENCODE_CONFIG" in source


def test_env_opencode_config_dir_replaces_global_directory(tmp_path: Path) -> None:
    custom_dir = tmp_path / "custom-config"
    _write(custom_dir / "opencode.jsonc")
    _write(tmp_path / "xdg" / "opencode" / "opencode.jsonc")
    env = _env(tmp_path, OPENCODE_CONFIG_DIR=str(custom_dir))
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32")
    assert result.global_dir == custom_dir.absolute()
    assert [c.path for c in result.writable] == [(custom_dir / "opencode.jsonc").absolute()]


def test_opencode_config_content_is_note_only(tmp_path: Path) -> None:
    env = _env(tmp_path, OPENCODE_CONFIG_CONTENT='{"model":"openrouter/a/b"}')
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32")
    assert result.writable == []
    assert any("OPENCODE_CONFIG_CONTENT" in note for note in result.notes)
    assert result.default_new_path is not None


def test_multiple_configs_require_explicit_choice(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = tmp_path / "project"
    global_file = tmp_path / "xdg" / "opencode" / "opencode.jsonc"
    project_file = project / "opencode.jsonc"
    _write(global_file)
    _write(project_file)
    result = discover_configs(cwd=project, env=env, platform="win32")
    assert len(result.writable) == 2
    with pytest.raises(DiscoveryError, match="Multiple OpenCode configuration files"):
        choose_write_target(result)
    selected, source = choose_write_target(result, cli_config=str(project_file))
    assert selected == project_file.absolute() and source == "command line --config"
    selected2, source2 = choose_write_target(result, settings_config=str(global_file))
    assert selected2 == global_file.absolute() and source2 == "tool settings config_path"
    # Directory path is rejected.
    with pytest.raises(DiscoveryError):
        choose_write_target(result, cli_config=str(project))


def test_multiple_configs_interactive_choice(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = tmp_path / "project"
    global_file = tmp_path / "xdg" / "opencode" / "opencode.jsonc"
    project_file = project / "opencode.jsonc"
    _write(global_file)
    _write(project_file)
    result = discover_configs(cwd=project, env=env, platform="win32")
    prompts: list[str] = []
    selected, source = choose_write_target(
        result,
        interactive=True,
        input_fn=lambda _prompt: "2",
        print_fn=prompts.append,
    )
    assert selected == project_file.absolute()
    assert source == "selected interactively"
    assert any("Multiple OpenCode" in line for line in prompts)
    with pytest.raises(DiscoveryError):
        choose_write_target(
            result, interactive=True, input_fn=lambda _prompt: "9", print_fn=lambda _: None
        )
    with pytest.raises(DiscoveryError):
        choose_write_target(
            result, interactive=True, input_fn=lambda _prompt: "", print_fn=lambda _: None
        )


def test_saved_target_is_used_when_valid(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = tmp_path / "project"
    global_file = tmp_path / "xdg" / "opencode" / "opencode.jsonc"
    project_file = project / "opencode.jsonc"
    _write(global_file)
    _write(project_file)
    paths = AppPaths.resolve(env=env, platform="win32")
    LastTargetStore(paths).save(project_file)
    result = discover_configs(cwd=project, env=env, platform="win32", paths=paths)
    assert result.saved_target == str(project_file.absolute())
    selected, source = choose_write_target(result)
    assert selected == project_file.absolute()
    assert source == "saved target"


def test_saved_explicit_target_outside_discovery_is_used_if_exists(tmp_path: Path) -> None:
    env = _env(tmp_path)
    paths = AppPaths.resolve(env=env, platform="win32")
    custom = tmp_path / "elsewhere" / "custom.jsonc"
    _write(custom)
    LastTargetStore(paths).save(custom)
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32", paths=paths)
    selected, source = choose_write_target(result)
    assert selected == custom.absolute() and source == "saved target"


def test_saved_target_missing_with_other_candidates_is_not_silently_recreated(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    project = tmp_path / "project"
    _write(project / "opencode.jsonc")
    paths = AppPaths.resolve(env=env, platform="win32")
    LastTargetStore(paths).save(tmp_path / "deleted" / "opencode.jsonc")
    result = discover_configs(cwd=project, env=env, platform="win32", paths=paths)
    with pytest.raises(DiscoveryError):
        choose_write_target(result)


def test_saved_target_missing_and_no_candidates_recreates_saved_path(tmp_path: Path) -> None:
    env = _env(tmp_path)
    paths = AppPaths.resolve(env=env, platform="win32")
    saved = tmp_path / "deleted" / "opencode.jsonc"
    LastTargetStore(paths).save(saved)
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32", paths=paths)
    target, source = choose_write_target(result)
    assert target == saved.absolute() and "saved target" in source


def test_no_config_selects_default_new_global_path(tmp_path: Path) -> None:
    env = _env(tmp_path)
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32")
    assert result.writable == []
    target, source = choose_write_target(result)
    assert target == (tmp_path / "xdg" / "opencode" / "opencode.jsonc").absolute()
    assert "default new global" in source


def test_system_config_is_discovered_read_only(tmp_path: Path) -> None:
    env = _env(tmp_path)
    system_file = tmp_path / "programdata" / "opencode" / "opencode.json"
    _write(system_file)
    result = discover_configs(cwd=tmp_path / "project", env=env, platform="win32")
    system_candidates = [c for c in result.candidates if c.kind == "system"]
    assert len(system_candidates) == 1
    assert system_candidates[0].writable is False
    assert system_candidates[0].read_only_reason
    assert system_candidates[0] not in result.writable


def test_standard_system_config_paths_are_preserved(tmp_path: Path) -> None:
    env = _env(tmp_path)
    assert _system_config_dir(env, "linux") == Path("/etc/opencode")
    assert _system_config_dir(env, "darwin") == Path("/Library/Application Support/opencode")


def test_posix_system_config_uses_substituted_temp_directory(
    session_profile: SessionProfile,
) -> None:
    case = session_profile.new_case_dir("posix-system")
    system_file = session_profile.system_dir / "opencode.json"
    _write(system_file, '{"model": "a/b"}')
    env = session_profile.environment()
    env.update(
        {
            "XDG_CONFIG_HOME": str(case / "xdg"),
            "OPENCODE_PROVIDER_SYNC_HOME": str(case / "app"),
        }
    )
    try:
        for platform in ("linux", "darwin"):
            result = discover_configs(cwd=case / "project", env=env, platform=platform)
            system_candidates = [c for c in result.candidates if c.kind == "system"]
            assert len(system_candidates) == 1
            assert system_candidates[0].path == system_file.absolute()
            assert system_candidates[0].writable is False
            assert system_candidates[0].read_only_reason
    finally:
        system_file.unlink(missing_ok=True)


def test_deduplicates_same_path_from_env_and_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project_file = project / "opencode.jsonc"
    _write(project_file)
    env = _env(tmp_path, OPENCODE_CONFIG=str(project_file))
    result = discover_configs(cwd=project, env=env, platform="win32")
    matches = [c for c in result.candidates if c.path == project_file.absolute()]
    assert len(matches) == 1
    assert matches[0].kind == "env-file"
