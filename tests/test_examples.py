from __future__ import annotations

import copy
from pathlib import Path

from opencode_provider_sync import __version__
from opencode_provider_sync.config import ConfigDocument, check_config_structure
from opencode_provider_sync.settings import load_settings

ROOT = Path(__file__).resolve().parent.parent


def test_package_version_matches_pyproject() -> None:
    import re

    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'(?m)^version = "([^"]+)"', text)
    assert match is not None
    assert match.group(1) == __version__ == "0.2.0"


def test_mypy_tomli_fallback_configuration_is_environment_independent() -> None:
    # Regression: on Python 3.10 tomli is installed and mypy would reject an unused
    # ``# type: ignore[import-not-found]``; on newer Python it is missing and needs the
    # module override. The fallback must be clean in both situations.
    settings_text = (ROOT / "src" / "opencode_provider_sync" / "settings.py").read_text(
        encoding="utf-8"
    )
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "import tomli as tomllib\n" in settings_text
    assert "import tomli as tomllib  # type: ignore" not in settings_text
    assert 'module = "tomli"' in pyproject_text
    assert "ignore_missing_imports = true" in pyproject_text
    assert 'tomli>=2.0.1; python_version < "3.11"' in pyproject_text


def test_example_tool_settings_load() -> None:
    path = ROOT / "examples" / "config.toml"
    settings = load_settings(path, explicit=True)
    assert settings.sort == "request_cost"
    assert settings.cache.ttl_seconds == 6 * 3600
    assert settings.cost.input_tokens == 10000
    assert settings.cost.output_tokens == 2000
    assert settings.backups.keep == 10
    assert settings.schedule.time == "08:00"
    assert settings.filters.require_tools is False
    assert settings.preferred_providers == ["venice", "together"]
    assert settings.reasoning.mode == "disabled"
    assert settings.max_providers == 0
    assert settings.max_variants == 0
    assert settings.always_include_providers == []
    assert settings.model_overrides == {}


def test_example_opencode_before_and_after() -> None:
    before = ConfigDocument.load(ROOT / "examples" / "opencode.before.jsonc")
    after = ConfigDocument.load(ROOT / "examples" / "opencode.after.jsonc")
    assert check_config_structure(before.data) == []
    assert check_config_structure(after.data) == []

    # Everything except the managed provider variants array is identical.
    expected = copy.deepcopy(before.data)
    variants = expected["providers"]["openrouter"]["models"]["deepseek/deepseek-v3.2"]["variants"]
    variants.extend(
        [
            {
                "id": "Provider: Venice",
                "body": {"provider": {"only": ["venice/fp8"], "allow_fallbacks": False}},
            },
            {
                "id": "Provider: Together",
                "body": {"provider": {"only": ["together"], "allow_fallbacks": False}},
            },
            {
                "id": "Provider: Auto (OpenRouter)",
                "body": {"provider": {"sort": "price"}},
            },
        ]
    )
    assert after.data == expected
    # No real-looking secret values are present in examples.
    text = (ROOT / "examples" / "opencode.after.jsonc").read_text(encoding="utf-8")
    assert "sk-" not in text
    assert "{env:ACME_API_KEY}" in text
    # User variant and comment are preserved.
    assert '"id": "high"' in text
    assert "// User-defined reasoning variant: untouched." in text
