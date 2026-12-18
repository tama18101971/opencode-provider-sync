"""S14 shared TOML draft, format preservation and V1 diagnostics."""

from __future__ import annotations

import codecs
import importlib.util
from pathlib import Path

import pytest

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib  # type: ignore[no-redef]

import opencode_provider_sync.cli as cli
import opencode_provider_sync.gui.draft as draft_module
from opencode_provider_sync.errors import SettingsError
from opencode_provider_sync.gui.draft import (
    SettingsDraft,
    _draft_bytes,
    edit_text,
    edit_value,
    open_draft,
    validate_draft,
)
from opencode_provider_sync.settings import (
    UnknownSettingError,
    parse_settings,
    parse_settings_bytes,
)

MODEL = "vendor/model.v1"
HAS_TOMLKIT = importlib.util.find_spec("tomlkit") is not None
requires_tomlkit = pytest.mark.skipif(
    not HAS_TOMLKIT, reason="TOMLKit extra is not installed in this environment"
)


def _write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="")


@requires_tomlkit
def test_open_draft_missing_file_keeps_defaults_without_creating_anything(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "config.toml"
    draft = open_draft(path)
    assert isinstance(draft, SettingsDraft)
    assert draft.original_snapshot.exists is False
    assert draft.text == ""
    assert draft.original_text == ""
    assert draft.dirty is False
    assert draft.revision == 0
    assert draft.issues == ()
    assert draft.settings is not None
    assert draft.settings.base_dir == path.parent
    assert not path.exists()
    assert not path.parent.exists()
    edit_value(draft, ("filters", "min_context"), 32000)
    assert draft.settings is not None
    assert draft.settings.filters.min_context == 32000
    assert draft.text == "[filters]\nmin_context = 32000\n"
    assert not path.exists()


def test_open_draft_access_error_is_not_treated_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "settings-dir"
    directory.mkdir()
    with pytest.raises(SettingsError) as exc_info:
        open_draft(directory)
    assert "not found" not in str(exc_info.value).lower()

    path = tmp_path / "denied.toml"
    path.write_text('sort = "name"\n', encoding="utf-8")
    original_read_bytes = Path.read_bytes

    def denied(self: Path) -> bytes:
        if self == path:
            raise PermissionError("denied")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(SettingsError) as denied_info:
        open_draft(path)
    assert "not found" not in str(denied_info.value).lower()


@requires_tomlkit
def test_noop_is_byte_identical_and_never_writes(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    text = (
        "# leading comment\n"
        "sort = 'request_cost' # keep quote style\n"
        'models = ["a", "b"]\n'
        "filters.require_tools = false # dotted form\n"
        'filters.max_input_price_per_million = "1.50" # exact price\n'
        'backups = { dir = "bak", keep = 3 } # inline form\n'
        '[model_overrides."vendor/model.v1"]\n'
        "max_providers = 2 # override comment\n"
    )
    _write(path, text)
    raw_before = path.read_bytes()
    draft = open_draft(path)
    assert draft.settings is not None
    assert draft.issues == ()
    assert draft.dirty is False
    assert draft.revision == 0
    before_text = draft.text
    before_bytes = _draft_bytes(draft)
    assert before_bytes == raw_before

    edit_value(draft, ("sort",), "request_cost")
    edit_value(draft, ("models",), ["a", "b"])
    edit_value(draft, ("filters", "require_tools"), False)
    edit_value(draft, ("filters", "max_input_price_per_million"), "1.5")
    edit_value(draft, ("backups", "dir"), "bak")
    edit_value(draft, ("backups", "keep"), 3)
    edit_value(draft, ("model_overrides", MODEL, "max_providers"), 2)
    edit_value(draft, ("min_providers",), None)

    assert draft.text == before_text
    assert _draft_bytes(draft) == before_bytes
    assert draft.dirty is False
    assert draft.revision == 0
    assert validate_draft(draft) == ()
    assert path.read_bytes() == raw_before


@requires_tomlkit
def test_edit_existing_preserves_neighbors_comments_and_quote_style(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    text = (
        "# header comment\n"
        "sort = 'request_cost'\n"
        "models = [\n"
        '  "vendor/one", # first model\n'
        '  "vendor/two", # second model\n'
        "]\n"
        "filters.require_tools = false # dotted line\n"
        "filters.max_input_price_per_million = '1.50' # price line\n"
        'backups = { dir = "bak", keep = 3 } # inline line\n'
        '[model_overrides."vendor/model.v1"]\n'
        "max_providers = 2 # override line\n"
        '[model_overrides."vendor/model.v1".filters]\n'
        "# nested filter comment\n"
        "min_context = 1000 # min context line\n"
    )
    _write(path, text)
    raw_before = path.read_bytes()
    draft = open_draft(path)
    assert draft.settings is not None

    edit_value(draft, ("sort",), "priority")
    edit_value(draft, ("models",), ["vendor/one", "vendor/three"])
    edit_value(draft, ("filters", "require_tools"), True)
    edit_value(draft, ("filters", "max_input_price_per_million"), "2.5")
    edit_value(draft, ("backups", "dir"), "new-bak")
    edit_value(draft, ("backups", "keep"), 7)
    edit_value(draft, ("model_overrides", MODEL, "max_providers"), 5)
    edit_value(draft, ("model_overrides", MODEL, "filters", "min_context"), 2000)

    expected = (
        "# header comment\n"
        "sort = 'priority'\n"
        "models = [\n"
        '  "vendor/one", # first model\n'
        '  "vendor/three", # second model\n'
        "]\n"
        "filters.require_tools = true # dotted line\n"
        "filters.max_input_price_per_million = '2.5' # price line\n"
        'backups = { dir = "new-bak", keep = 7 } # inline line\n'
        '[model_overrides."vendor/model.v1"]\n'
        "max_providers = 5 # override line\n"
        '[model_overrides."vendor/model.v1".filters]\n'
        "# nested filter comment\n"
        "min_context = 2000 # min context line\n"
    )
    assert draft.text == expected
    assert draft.dirty is True
    assert draft.revision == 8
    assert draft.settings is not None
    assert draft.settings.sort == "priority"
    assert draft.settings.models == ["vendor/one", "vendor/three"]
    assert draft.settings.filters.require_tools is True
    assert str(draft.settings.filters.max_input_price_per_million) == "2.5"
    assert draft.settings.backups.dir == "new-bak"
    assert draft.settings.backups.keep == 7
    assert draft.settings.model_overrides[MODEL].max_providers == 5
    assert draft.settings.model_overrides[MODEL].filters.min_context == 2000
    assert path.read_bytes() == raw_before


@requires_tomlkit
def test_none_deletes_only_local_key_and_preserves_tables_and_comments(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    text = (
        "max_providers = 4\n"
        "[filters]\n"
        "# keep this empty commented table\n"
        "require_tools = true\n"
        "[backups]\n"
        "keep = 8\n"
        'dir = "bak"\n'
        '[model_overrides."vendor/model.v1"]\n'
        "max_providers = 2 # local override\n"
        'sort = "name"\n'
    )
    _write(path, text)
    draft = open_draft(path)
    assert draft.settings is not None
    assert draft.settings.model_overrides[MODEL].max_providers == 2

    edit_value(draft, ("model_overrides", MODEL, "max_providers"), None)
    assert draft.settings is not None
    assert draft.settings.model_overrides[MODEL].max_providers is None
    assert draft.settings.for_model(MODEL).max_providers == 4
    assert "max_providers = 2" not in draft.text
    assert 'sort = "name"' in draft.text

    edit_value(draft, ("filters", "require_tools"), None)
    assert draft.settings is not None
    assert draft.settings.filters.require_tools is False
    assert "[filters]" in draft.text
    assert "# keep this empty commented table" in draft.text
    assert "require_tools" not in draft.text

    edit_value(draft, ("backups", "dir"), None)
    assert draft.settings is not None
    assert draft.settings.backups.dir is None
    assert "keep = 8" in draft.text
    assert "dir" not in draft.text

    revision = draft.revision
    edit_value(draft, ("backups", "dir"), None)
    edit_value(draft, ("model_overrides", "unknown/model", "max_providers"), None)
    assert draft.revision == revision


@requires_tomlkit
def test_insert_new_keys_uses_short_or_nested_form_and_validates(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    text = (
        "# top\n"
        "max_providers = 4\n"
        "[filters]\n"
        "require_tools = false # keep\n"
        "[backups]\n"
        'dir = "bak"\n'
    )
    _write(path, text)
    draft = open_draft(path)
    assert draft.settings is not None
    revision = draft.revision

    edit_value(draft, ("min_providers",), 3)
    edit_value(draft, ("filters", "min_context"), 64000)
    edit_value(draft, ("model_overrides", MODEL, "filters", "min_context"), 1000)
    edit_value(draft, ("backups", "keep"), 5)

    assert draft.settings is not None
    assert draft.settings.min_providers == 3
    assert draft.settings.filters.min_context == 64000
    assert draft.settings.model_overrides[MODEL].filters.min_context == 1000
    assert draft.settings.backups.keep == 5
    assert draft.revision == revision + 4
    assert "min_providers = 3\n" in draft.text
    assert "require_tools = false # keep\nmin_context = 64000\n" in draft.text
    assert f'[model_overrides."{MODEL}".filters]\nmin_context = 1000\n' in draft.text
    assert 'dir = "bak"\nkeep = 5\n' in draft.text
    assert path.read_text(encoding="utf-8") == text


@requires_tomlkit
def test_dotted_and_inline_forms_are_edited_in_place(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    text = "filters.require_tools = false\nbackups = { dir = 'bak', keep = 3 } # inline comment\n"
    _write(path, text)
    draft = open_draft(path)
    assert draft.settings is not None
    edit_value(draft, ("filters", "require_tools"), True)
    edit_value(draft, ("backups", "keep"), 9)
    assert draft.text == (
        "filters.require_tools = true\nbackups = { dir = 'bak', keep = 9 } # inline comment\n"
    )
    assert draft.settings is not None
    assert draft.settings.backups.keep == 9
    edit_value(draft, ("backups", "dir"), None)
    assert draft.text == ("filters.require_tools = true\nbackups = { keep = 9 } # inline comment\n")
    assert draft.settings is not None
    assert draft.settings.backups.dir is None


@requires_tomlkit
def test_model_override_with_dot_and_inline_forms(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    text = f'model_overrides = {{ "{MODEL}" = {{ filters = {{ min_context = 10 }} }} }}\n'
    _write(path, text)
    draft = open_draft(path)
    assert draft.settings is not None
    assert draft.settings.model_overrides[MODEL].filters.min_context == 10
    edit_value(draft, ("model_overrides", MODEL, "filters", "min_context"), 20)
    edit_value(draft, ("model_overrides", MODEL, "filters", "require_tools"), True)
    assert draft.settings is not None
    assert draft.settings.model_overrides[MODEL].filters.min_context == 20
    assert draft.settings.model_overrides[MODEL].filters.require_tools is True
    assert draft.text == (
        f'model_overrides = {{ "{MODEL}" = {{ filters = {{ min_context = 20, '
        "require_tools = true } } }\n"
    )


@requires_tomlkit
def test_array_edits_preserve_comments_and_item_quote_style(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    text = "models = [\n  'vendor/one', # keep first\n  \"vendor/two\", # keep second\n]\n"
    _write(path, text)
    draft = open_draft(path)
    assert draft.settings is not None
    edit_value(draft, ("models",), ["vendor/one", "vendor/changed"])
    assert draft.settings is not None
    assert draft.settings.models == ["vendor/one", "vendor/changed"]
    assert "# keep first" in draft.text
    assert "# keep second" in draft.text
    assert "  'vendor/one', # keep first\n" in draft.text
    assert '  "vendor/changed", # keep second\n' in draft.text

    edit_value(draft, ("models",), ["vendor/one", "vendor/changed", "vendor/three"])
    assert draft.settings is not None
    assert draft.settings.models == ["vendor/one", "vendor/changed", "vendor/three"]
    assert "# keep first" in draft.text
    assert "# keep second" in draft.text
    assert '  "vendor/three",\n' in draft.text

    edit_value(draft, ("models",), ["vendor/one"])
    assert draft.settings is not None
    assert draft.settings.models == ["vendor/one"]
    assert "# keep first" in draft.text
    assert "# keep second" not in draft.text
    assert parse_settings_bytes(_draft_bytes(draft), base_dir=tmp_path).models == ["vendor/one"]


@requires_tomlkit
def test_single_line_and_empty_arrays(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    _write(path, 'models = []\nexclude_models = ["a", "b"]\n')
    draft = open_draft(path)
    assert draft.settings is not None
    edit_value(draft, ("models",), ["x", "y"])
    edit_value(draft, ("exclude_models",), ["a", "b", "c"])
    edit_value(draft, ("exclude_models",), ["a"])
    assert draft.settings is not None
    assert draft.settings.models == ["x", "y"]
    assert draft.settings.exclude_models == ["a"]
    assert 'models = ["x", "y"]' in draft.text
    assert 'exclude_models = ["a"]' in draft.text


@requires_tomlkit
def test_bom_crlf_and_final_newline_are_retained(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    raw = codecs.BOM_UTF8 + (
        b'# comment\r\nsort = "name" # trailing\r\n[filters]\r\nrequire_tools = false\r\n'
    )
    _write_bytes(path, raw)
    draft = open_draft(path)
    assert draft.bom is True
    assert draft.newline == "\r\n"
    assert draft.mixed_newlines is False
    assert "\r" not in draft.text
    assert draft.dirty is False
    assert draft.settings is not None
    assert validate_draft(draft) == ()
    assert _draft_bytes(draft) == raw

    edit_value(draft, ("sort",), "output")
    rendered = _draft_bytes(draft)
    assert rendered.startswith(codecs.BOM_UTF8)
    assert b"\r\n" in rendered
    assert rendered.count(b"\n") == rendered.count(b"\r\n")
    parsed = parse_settings_bytes(rendered, base_dir=tmp_path)
    assert parsed.sort == "output"
    assert parsed.filters.require_tools is False
    assert "# comment\r\n" in rendered.decode("utf-8-sig")
    assert "# trailing\r\n" in rendered.decode("utf-8-sig")

    no_final = tmp_path / "no-final.toml"
    _write(no_final, 'sort = "name"')
    draft_no_final = open_draft(no_final)
    assert draft_no_final.settings is not None
    edit_value(draft_no_final, ("sort",), "input")
    assert _draft_bytes(draft_no_final) == b'sort = "input"'


@requires_tomlkit
def test_mixed_newlines_are_not_silently_normalized(tmp_path: Path) -> None:
    path = tmp_path / "mixed.toml"
    raw = b'sort = "name"\r\n[filters]\nrequire_tools = false\r\n'
    _write_bytes(path, raw)
    draft = open_draft(path)
    assert draft.mixed_newlines is True
    assert draft.newline == "\r\n"
    assert draft.settings is not None
    assert _draft_bytes(draft) == raw
    edit_value(draft, ("filters", "require_tools"), True)
    rendered = _draft_bytes(draft)
    assert b"[filters]\n" in rendered
    assert b"require_tools = true\r\n" in rendered
    assert parse_settings_bytes(rendered, base_dir=tmp_path).filters.require_tools is True


@requires_tomlkit
def test_broken_text_is_available_without_ast_and_form_never_patches_it(tmp_path: Path) -> None:
    path = tmp_path / "broken.toml"
    raw = codecs.BOM_UTF8 + (b'# broken comment\r\nroot_typo = 1\r\nbroken = "unterminated\r\n')
    _write_bytes(path, raw)
    draft = open_draft(path)
    assert draft.settings is None
    assert draft.document is None
    assert draft.issues
    assert draft.issues[0].code == "toml_syntax"
    assert draft.issues[0].field is None
    assert draft.issues[0].line == 3
    assert draft.issues[0].column is not None
    assert "# broken comment" in draft.text
    assert "root_typo = 1" in draft.text
    assert 'broken = "unterminated' in draft.text
    assert draft.bom is True

    before_text = draft.text
    edit_value(draft, ("min_providers",), 3)
    edit_value(draft, ("root_typo",), None)
    assert draft.text == before_text
    assert draft.revision == 0
    assert path.read_bytes() == raw

    edit_text(draft, "new = [\n")
    assert draft.text == "new = [\n"
    assert draft.settings is None
    assert draft.dirty is True
    assert draft.revision == 1
    issues = validate_draft(draft)
    assert issues[0].code == "toml_syntax"
    assert issues[0].line == 2
    assert draft.text == "new = [\n"
    assert path.read_bytes() == raw

    edit_text(draft, "sort = 'name'\n")
    assert draft.dirty is True
    assert validate_draft(draft) == ()
    assert draft.settings is not None
    assert draft.settings.sort == "name"
    assert draft.revision == 2


@requires_tomlkit
def test_edit_text_revision_dirty_undo_and_restore_original(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    _write(path, 'sort = "name"\n')
    draft = open_draft(path)
    original_text = draft.text
    edit_text(draft, original_text)
    assert draft.revision == 0
    assert draft.dirty is False
    edit_text(draft, 'sort = "output"\n')
    assert draft.revision == 1
    assert draft.dirty is True
    assert draft.settings is None
    assert draft.text == 'sort = "output"\n'
    edit_text(draft, original_text)
    assert draft.revision == 2
    assert draft.dirty is False
    assert validate_draft(draft) == ()
    assert draft.settings is not None
    assert path.read_text(encoding="utf-8") == original_text


def test_unknown_root_keys_report_exact_segments_and_are_not_removed(tmp_path: Path) -> None:
    path = tmp_path / "root-unknown.toml"
    text = "min_providerz = 2\nanother_typo = true\n"
    _write(path, text)
    draft = open_draft(path)
    assert draft.settings is None
    assert draft.document is None
    assert [issue.code for issue in draft.issues] == ["unknown_setting", "unknown_setting"]
    assert [issue.field for issue in draft.issues] == ["another_typo", "min_providerz"]
    assert "min_providerz = 2" in draft.text
    assert "another_typo = true" in draft.text

    with pytest.raises(UnknownSettingError) as exc_info:
        parse_settings({"min_providerz": 2, "another_typo": True})
    exc = exc_info.value
    assert isinstance(exc, SettingsError)
    assert exc.code == "unknown_setting"
    assert exc.path == ("another_typo",)
    assert exc.paths == (("another_typo",), ("min_providerz",))
    assert str(exc) == "Unknown setting(s) in [root]: another_typo, min_providerz"


def test_unknown_filter_key_reports_exact_segment_and_cli_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "filter-unknown.toml"
    _write(path, "[filters]\nmin_bitz = 4\n")
    draft = open_draft(path)
    assert draft.issues[0].code == "unknown_setting"
    assert draft.issues[0].field == "filters.min_bitz"
    assert draft.issues[0].message == "Unknown setting(s) in [filters]: min_bitz"

    result = cli.main(["validate", "--settings", str(path)])
    captured = capsys.readouterr()
    assert result == 1
    assert "error: Unknown setting(s) in [filters]: min_bitz" in captured.err
    assert path.read_text(encoding="utf-8") == "[filters]\nmin_bitz = 4\n"


def test_unknown_override_key_uses_quoted_model_id_and_keeps_cli_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "override-unknown.toml"
    text = f'[model_overrides."{MODEL}".filters]\nmin_bitz = 4\nother_typo = 1\n'
    _write(path, text)
    draft = open_draft(path)
    assert draft.settings is None
    assert [issue.code for issue in draft.issues] == ["unknown_setting", "unknown_setting"]
    assert [issue.field for issue in draft.issues] == [
        f'model_overrides."{MODEL}".filters.min_bitz',
        f'model_overrides."{MODEL}".filters.other_typo',
    ]
    assert "min_bitz = 4" in draft.text
    assert "other_typo = 1" in draft.text

    raw = text.encode("utf-8")
    with pytest.raises(UnknownSettingError) as exc_info:
        parse_settings_bytes(raw, base_dir=tmp_path, source=path)
    exc = exc_info.value
    assert exc.paths == (
        ("model_overrides", MODEL, "filters", "min_bitz"),
        ("model_overrides", MODEL, "filters", "other_typo"),
    )
    assert (
        str(exc) == f"Unknown setting(s) in [model_overrides.{MODEL}.filters]: min_bitz, other_typo"
    )

    result = cli.main(["validate", "--settings", str(path)])
    captured = capsys.readouterr()
    assert result == 1
    assert (
        f"error: Unknown setting(s) in [model_overrides.{MODEL}.filters]: min_bitz, other_typo"
    ) in captured.err
    assert path.read_bytes() == raw


def test_unknown_override_top_level_key_reports_exact_segments() -> None:
    with pytest.raises(UnknownSettingError) as exc_info:
        parse_settings({"model_overrides": {MODEL: {"unknown_override": 1}}})
    exc = exc_info.value
    assert exc.paths == (("model_overrides", MODEL, "unknown_override"),)
    assert str(exc) == f"Unknown setting(s) in [model_overrides.{MODEL}]: unknown_override"


@requires_tomlkit
def test_unknown_key_can_be_fixed_in_text_then_revalidated(tmp_path: Path) -> None:
    path = tmp_path / "fix.toml"
    _write(path, 'sort = "name"\nroot_typo = 1 # comment\n')
    draft = open_draft(path)
    assert draft.settings is None
    assert draft.issues[0].field == "root_typo"
    edit_text(draft, 'sort = "name"\n# kept comment\n')
    assert validate_draft(draft) == ()
    assert draft.settings is not None
    assert draft.settings.sort == "name"


@requires_tomlkit
def test_invalid_value_edit_keeps_buffer_and_disables_until_revalidated(tmp_path: Path) -> None:
    path = tmp_path / "invalid-edit.toml"
    _write(path, "min_providers = 2\n")
    draft = open_draft(path)
    assert draft.settings is not None
    edit_value(draft, ("min_providers",), 0)
    assert draft.text == "min_providers = 0\n"
    assert draft.dirty is True
    assert draft.revision == 1
    assert draft.settings is None
    assert draft.issues[0].code == "settings_invalid"
    assert draft.issues[0].field == "settings"

    edit_value(draft, ("min_providers",), 2)
    assert draft.text == "min_providers = 0\n"
    assert draft.revision == 1

    edit_text(draft, "min_providers = 2\n")
    assert validate_draft(draft) == ()
    assert draft.settings is not None
    assert draft.settings.min_providers == 2
    assert draft.dirty is False


@requires_tomlkit
def test_array_edits_keep_order_and_validity_with_compact_brackets(tmp_path: Path) -> None:
    path = tmp_path / "compact-array.toml"
    _write(path, 'models = [\n  "a", "b"] # keep trailing comment\nsort = "name"\n')
    draft = open_draft(path)
    assert draft.settings is not None

    edit_value(draft, ("models",), ["a", "x", "b"])
    assert draft.settings is not None
    assert draft.settings.models == ["a", "x", "b"]
    assert '  "a", "x", "b"] # keep trailing comment\n' in draft.text

    edit_value(draft, ("models",), ["a"])
    assert draft.settings is not None
    assert draft.settings.models == ["a"]
    assert draft.text == 'models = [\n  "a"] # keep trailing comment\nsort = "name"\n'

    close_on_same_line = tmp_path / "close-same-line.toml"
    _write(
        close_on_same_line,
        'models = [\n  "a",\n  "b",] # close comment\nsort = "name"\n',
    )
    close_draft = open_draft(close_on_same_line)
    assert close_draft.settings is not None
    edit_value(close_draft, ("models",), ["a"])
    assert close_draft.settings is not None
    assert close_draft.settings.models == ["a"]
    assert "close comment" in close_draft.text
    edit_value(close_draft, ("models",), ["a", "b", "c"])
    assert close_draft.settings is not None
    assert close_draft.settings.models == ["a", "b", "c"]
    assert "close comment" in close_draft.text


@requires_tomlkit
def test_array_edits_preserve_comments_with_delayed_commas(tmp_path: Path) -> None:
    path = tmp_path / "delayed-commas.toml"
    _write(
        path,
        "models = [\n"
        '  "a", # keep first\n'
        '  "b"\n'
        "  # keep trailing comment\n"
        "  ,\n"
        "]\n"
        'sort = "name"\n',
    )
    draft = open_draft(path)
    assert draft.settings is not None
    edit_value(draft, ("models",), ["a", "b", "c"])
    assert draft.settings is not None
    assert draft.settings.models == ["a", "b", "c"]
    assert "# keep first" in draft.text
    assert "# keep trailing comment" in draft.text
    assert draft.settings.sort == "name"

    second = tmp_path / "delayed-comma-removal.toml"
    _write(
        second,
        'models = [\n  "a"\n  # comma comment\n  , "b"\n]\n',
    )
    second_draft = open_draft(second)
    assert second_draft.settings is not None
    edit_value(second_draft, ("models",), ["b"])
    assert second_draft.settings is not None
    assert second_draft.settings.models == ["b"]
    assert '"b"' in second_draft.text


@requires_tomlkit
def test_multiline_basic_string_edit_preserves_backslashes_and_leading_newline(
    tmp_path: Path,
) -> None:
    path = tmp_path / "multiline-string.toml"
    _write(
        path,
        'models = [\n  """first""",\n  """second""",\n]\nsort = "name"\n',
    )
    draft = open_draft(path)
    assert draft.settings is not None
    values = ["x\\ny\na\\nb", "\nlead\\nvalue"]
    edit_value(draft, ("models",), values)
    assert draft.settings is not None
    assert draft.settings.sort == "name"
    assert '"""' in draft.text
    parsed = tomllib.loads(_draft_bytes(draft).decode("utf-8-sig"))
    assert parsed["models"] == values


@requires_tomlkit
def test_inserted_key_preserves_missing_final_newline(tmp_path: Path) -> None:
    path = tmp_path / "no-final.toml"
    _write_bytes(path, b'sort = "name"')
    draft = open_draft(path)
    assert draft.settings is not None
    edit_value(draft, ("min_providers",), 3)
    assert draft.text == 'sort = "name"\nmin_providers = 3'
    assert _draft_bytes(draft) == b'sort = "name"\nmin_providers = 3'
    assert draft.settings is not None
    assert draft.settings.min_providers == 3


@requires_tomlkit
def test_multiline_literal_string_edit_preserves_style_and_leading_newline(
    tmp_path: Path,
) -> None:
    path = tmp_path / "multiline-literal.toml"
    _write(
        path,
        "models = [\n  '''old one''',\n  '''old two''',\n]\nsort = 'name'\n",
    )
    draft = open_draft(path)
    assert draft.settings is not None
    values = ["line one\nline two", "\nleading\nvalue"]
    edit_value(draft, ("models",), values)
    assert draft.settings is not None
    assert draft.settings.models == [item.strip() for item in values]
    assert "'''" in draft.text
    assert "\n\nleading\nvalue'''" in draft.text
    parsed = tomllib.loads(_draft_bytes(draft).decode("utf-8-sig"))
    assert parsed["models"] == values
    revision = draft.revision
    edit_value(draft, ("models",), values)
    assert draft.revision == revision


def test_tomlkit_parser_mismatch_blocks_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeDocument:
        def unwrap(self) -> dict[str, object]:
            return {"min_providers": True}

    class FakeTomlKit:
        def parse(self, raw: str) -> FakeDocument:
            return FakeDocument()

    monkeypatch.setattr(draft_module, "_TOMLKIT", FakeTomlKit())
    path = tmp_path / "mismatch.toml"
    _write(path, "min_providers = 1\n")
    draft = open_draft(path)
    assert draft.settings is None
    assert draft.document is None
    assert [issue.code for issue in draft.issues] == ["toml_parser_mismatch"]
    assert path.read_text(encoding="utf-8") == "min_providers = 1\n"


def test_missing_tomlkit_is_not_masked_by_a_fallback_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(draft_module, "_TOMLKIT", None)
    path = tmp_path / "config.toml"
    text = 'sort = "name"\n'
    _write(path, text)
    draft = open_draft(path)
    assert draft.settings is None
    assert draft.document is None
    assert [issue.code for issue in draft.issues] == ["tomlkit_unavailable"]
    assert draft.text == text

    edit_value(draft, ("sort",), "priority")
    assert draft.text == text
    assert draft.revision == 0
    assert draft.dirty is False
    assert path.read_text(encoding="utf-8") == text


@requires_tomlkit
def test_edit_value_mutates_the_tomlkit_ast_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.toml"
    _write(path, 'sort = "name"\n')
    draft = open_draft(path)
    document = draft.document
    assert document is not None
    assert document.__class__.__module__.startswith("tomlkit")
    assert draft.settings is not None

    monkeypatch.setattr(draft_module, "validate_draft", lambda _draft: ())
    edit_value(draft, ("sort",), "priority")

    assert draft.document is document
    assert document["sort"].unwrap() == "priority"
    assert document.as_string() == 'sort = "priority"\n'
    assert draft.text == 'sort = "priority"\n'
