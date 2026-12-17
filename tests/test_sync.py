from __future__ import annotations

import codecs
import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints, make_model_info
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import (
    IncompleteResponseError,
    LockError,
    NetworkError,
    StateError,
    ToolError,
    TransactionConflictError,
    TransactionError,
)
from opencode_provider_sync.recovery import recovery_marker_path
from opencode_provider_sync.settings import (
    Filters,
    RoutingSettings,
    Settings,
)
from opencode_provider_sync.state import FileLock, StateStore
from opencode_provider_sync.sync import UpdateOptions, run_update

MODEL = "deepseek/test-model"
MODEL2 = "qwen/test-model-2"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def _config_text(models: list[str] | None = None, extra: str = "") -> str:
    model_refs = models if models is not None else [MODEL]
    lines = [
        "{",
        '  "$schema": "https://opencode.ai/config.json",',
        *[f'  "model": "openrouter/{model_refs[0]}",' if len(model_refs) == 1 else ""],
    ]
    lines = [line for line in lines if line != ""]
    if len(model_refs) > 1:
        lines.append('  "providers": {"openrouter": {"models": {')
        for model in model_refs:
            lines.append(f'    "{model}": {{}},')
        lines.append("  }}},")
    lines.append('  "theme": "my-theme",')
    if extra:
        lines.append(extra)
    lines.append("}")
    return "\n".join(lines) + "\n"


def _two_providers(model: str = MODEL) -> list:
    return make_endpoints(
        model,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _three_providers(model: str = MODEL) -> list:
    return make_endpoints(
        model,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
        make_endpoint("morph", "Morph", prompt="0.000003", completion="0.000003"),
    )


def _run(
    env: IsolatedEnv,
    target: Path,
    client: FakeClient,
    *,
    settings: Settings | None = None,
    options: UpdateOptions | None = None,
    interactive: bool = False,
    assume_yes: bool = True,
    input_fn=lambda _prompt: "y",
    print_fn=lambda _message: None,
):
    return run_update(
        target,
        "test",
        settings or Settings(),
        options or UpdateOptions(),
        env.paths,
        interactive=interactive,
        assume_yes=assume_yes,
        input_fn=input_fn,
        print_fn=print_fn,
        client=client,
    )


def _variants(target: Path, model: str = MODEL) -> list[dict]:
    doc = ConfigDocument.load(target)
    models = doc.openrouter_models_v2()
    if model not in models:
        return []
    variants = models[model].get("variants", [])
    return list(variants) if isinstance(variants, list) else []


def _backups(env: IsolatedEnv, target: Path):
    return BackupManager(env.paths.backups_dir_for_target(target)).list_backups()


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


def test_update_dry_run_writes_nothing_then_apply_writes_config_state_and_backup(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config_text(extra='  "providers": {"acme": {"apiKey": "sk-secret"}},')
    _write(target, original)
    client = FakeClient({MODEL: _two_providers()})
    result = _run(env, target, client, options=UpdateOptions(dry_run=True, show_diff=True))
    assert result.exit_code == 0
    assert result.config_changed is True
    assert result.applied is False
    assert "Provider: Venice" in result.diff
    assert _read_text(target) == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()
    assert not env.paths.cache_dir.exists()
    assert not env.paths.last_target_file.exists()

    result2 = _run(env, target, client)
    assert result2.exit_code == 0
    assert result2.applied is True
    assert result2.backup_name
    new_doc = ConfigDocument.load(target)
    assert new_doc.data["providers"]["acme"]["apiKey"] == "sk-secret"
    assert new_doc.data["theme"] == "my-theme"
    variants = _variants(target)
    assert [v["id"] for v in variants] == [
        "Provider: Venice",  # 10000*1e-6 + 2000*2e-6 = 0.014
        "Provider: Together",  # 10000*2e-6 + 2000*1e-6 = 0.022
        "Provider: Auto (OpenRouter)",
    ]
    assert variants[0]["body"] == {"provider": {"only": ["venice/fp8"], "allow_fallbacks": False}}
    backups = _backups(env, target)
    assert len(backups) == 1
    assert backups[0].reason == "pre-update"
    state, warnings = StateStore(env.paths, target).load()
    assert warnings == []
    assert set(state.models[MODEL].variants) == {
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    }


def test_second_run_is_idempotent_no_new_backup_or_state_change(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    client = FakeClient({MODEL: _two_providers()})
    first = _run(env, target, client)
    assert first.applied
    config_after = target.read_bytes()
    config_mtime = target.stat().st_mtime_ns
    state_file = StateStore(env.paths, target).path
    state_after = state_file.read_bytes()
    state_mtime = state_file.stat().st_mtime_ns
    backups_after = _backups(env, target)
    backup_dir = env.paths.backups_dir_for_target(target)
    backup_files_after = sorted(p.name for p in backup_dir.iterdir())

    second = _run(env, target, client)
    assert second.exit_code == 0
    assert second.config_changed is False
    assert second.state_changed is False
    assert second.applied is False
    assert target.read_bytes() == config_after
    assert target.stat().st_mtime_ns == config_mtime
    assert state_file.read_bytes() == state_after
    assert state_file.stat().st_mtime_ns == state_mtime
    assert _backups(env, target) == backups_after
    assert sorted(p.name for p in backup_dir.iterdir()) == backup_files_after


def test_dry_run_without_diff_does_not_print_diff(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    printed: list[str] = []
    result = _run(
        env,
        target,
        FakeClient({MODEL: _two_providers()}),
        options=UpdateOptions(dry_run=True),
        print_fn=printed.append,
    )
    assert result.diff != ""  # diff is computed in memory, but not printed without --diff
    assert all("--- " not in line for line in printed)
    assert any("Dry run" in line for line in printed)


def test_user_variants_preserved_and_name_conflicts_not_overwritten(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "model": "openrouter/deepseek/test-model",
  "providers": {
    "openrouter": {
      "models": {
        "deepseek/test-model": {
          "capabilities": {"reasoning": {"supported": true, "effort": ["low", "high"]}},
          "variants": [
            {"id": "high", "settings": {"reasoningEffort": "high"}},
            {"id": "Provider: Venice", "body": {"provider": {"only": ["my-custom-pin"]}}}
          ]
        }
      }
    }
  }
}
"""
    _write(target, text)
    client = FakeClient({MODEL: _two_providers()})
    result = _run(env, target, client)
    assert result.exit_code == 0
    assert any("conflict" in line and "Provider: Venice" in line for line in result.conflicts)
    variants = _variants(target)
    ids = [v["id"] for v in variants]
    assert ids.count("Provider: Venice") == 1
    venice = [v for v in variants if v["id"] == "Provider: Venice"][0]
    assert venice["body"] == {"provider": {"only": ["my-custom-pin"]}}  # untouched user variant
    assert "Provider: Together" in ids
    assert "Provider: Auto (OpenRouter)" in ids
    assert {"id": "high", "settings": {"reasoningEffort": "high"}} in variants
    assert ConfigDocument.load(target).data["providers"]["openrouter"]["models"][MODEL][
        "capabilities"
    ] == {"reasoning": {"supported": True, "effort": ["low", "high"]}}
    state, _ = StateStore(env.paths, target).load()
    assert "Provider: Venice" not in state.models[MODEL].variants
    assert "Provider: Together" in state.models[MODEL].variants


def test_missing_or_corrupt_state_treats_existing_variants_as_user_owned(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    # First create managed variants, then corrupt/delete the ownership state.
    _write(target, _config_text())
    client = FakeClient({MODEL: _two_providers()})
    _run(env, target, client)
    state_path = StateStore(env.paths, target).path
    state_path.unlink()
    config_before = target.read_bytes()
    result = _run(env, target, client)
    # Without ownership data, existing variants are user-owned: all desired ids conflict.
    assert result.config_changed is False
    assert target.read_bytes() == config_before
    assert any("conflict" in line for line in result.conflicts)
    # Changed endpoint data: provider disappears -> old variants must remain because they are not owned.
    client2 = FakeClient({MODEL: make_endpoints(MODEL, make_endpoint("morph", "Morph"))})
    before = target.read_bytes()
    result2 = _run(env, target, client2)
    assert result2.config_changed is False
    assert target.read_bytes() == before


def test_modified_owned_variant_becomes_user_owned_and_is_not_overwritten(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    client = FakeClient({MODEL: _two_providers()})
    _run(env, target, client)
    doc = ConfigDocument.load(target)
    variants = doc.data["providers"]["openrouter"]["models"][MODEL]["variants"]
    for variant in variants:
        if variant["id"] == "Provider: Venice":
            variant["body"] = {
                "provider": {"only": ["venice/fp8"], "allow_fallbacks": True},
                "user": "edited",
            }
    # Rewrite config as JSONC with the user modification.
    target.write_text(json.dumps(doc.data, indent=2) + "\n", encoding="utf-8", newline="")
    before_variants = _variants(target)
    # Change endpoint data: venice fallback flag changes in tool output, and provider morph appears.
    client2 = FakeClient({MODEL: _three_providers()})
    result = _run(env, target, client2)
    assert result.exit_code == 0
    assert any("modified by the user" in line for line in result.conflicts)
    after = _variants(target)
    edited = [v for v in after if v["id"] == "Provider: Venice"][0]
    assert edited["body"] == {
        "provider": {"only": ["venice/fp8"], "allow_fallbacks": True},
        "user": "edited",
    }
    state, _ = StateStore(env.paths, target).load()
    assert "Provider: Venice" not in state.models[MODEL].variants
    assert "Provider: Morph" in state.models[MODEL].variants
    assert before_variants  # sanity


def test_provider_disappears_new_provider_appears_and_cost_reorder(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    _run(env, target, FakeClient({MODEL: _three_providers()}))
    assert [v["id"] for v in _variants(target)][:3] == [
        "Provider: Venice",
        "Provider: Together",
        "Provider: Morph",
    ]
    assert len(_backups(env, target)) == 1

    # Morph disappears.
    result = _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert result.variants_removed == 1
    variants = _variants(target)
    assert [v["id"] for v in variants] == [
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    assert len(_backups(env, target)) == 2

    # A new cheaper provider appears.
    endpoints = _two_providers() + make_endpoints(
        MODEL, make_endpoint("cheap/fp8", "Cheap", prompt="0.0000001", completion="0.0000001")
    )
    result2 = _run(env, target, FakeClient({MODEL: endpoints}))
    assert result2.variants_added == 1
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Cheap",
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]

    # Cost change reorders providers.
    changed = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000005", completion="0.000005"),
        make_endpoint("together/fp8", "Together", prompt="0.0000001", completion="0.0000001"),
        make_endpoint("cheap/fp8", "Cheap", prompt="0.000003", completion="0.000003"),
    )
    result3 = _run(env, target, FakeClient({MODEL: changed}))
    assert result3.config_changed is True
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Together",
        "Provider: Cheap",
        "Provider: Venice",
        "Provider: Auto (OpenRouter)",
    ]


def test_empty_api_response_and_network_error_never_remove_variants(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    _run(env, target, FakeClient({MODEL: _two_providers()}))
    before = target.read_bytes()
    backups_before = len(_backups(env, target))

    empty = _run(env, target, FakeClient({MODEL: []}))
    # An empty endpoints list is treated as "no endpoints advertised", never as removal.
    assert empty.exit_code == 0
    assert empty.config_changed is False
    assert target.read_bytes() == before
    assert len(_backups(env, target)) == backups_before
    assert any("no endpoints" in line.lower() for line in empty.lines)
    assert empty.failures == []

    incomplete = _run(
        env, target, FakeClient({MODEL: IncompleteResponseError("truncated endpoints response")})
    )
    assert incomplete.exit_code == 1
    assert target.read_bytes() == before

    network = _run(env, target, FakeClient({MODEL: NetworkError("offline")}))
    assert network.exit_code == 1
    assert network.config_changed is False
    assert target.read_bytes() == before


def test_partial_failure_updates_successful_model_and_keeps_failed_model(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "deepseek/test-model": {},
        "qwen/test-model-2": {}
      }
    }
  }
}
"""
    _write(target, text)
    client = FakeClient({MODEL: _two_providers(), MODEL2: NetworkError("timeout")})
    result = _run(env, target, client)
    assert result.exit_code == 1
    assert result.variants_added == 3
    assert _variants(target, MODEL)
    assert _variants(target, MODEL2) == []
    assert result.failures and MODEL2 in result.failures[0]


def test_model_not_found_removes_tool_owned_variants_but_keeps_user(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "deepseek/test-model": {
          "variants": [
            {"id": "user-variant", "body": {"user": "me"}}
          ]
        }
      }
    }
  }
}
"""
    _write(target, text)
    _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert len(_variants(target)) == 4  # user + 2 pinned + auto
    result = _run(env, target, FakeClient({}))  # default 404
    assert result.exit_code == 0
    assert result.variants_removed == 3
    assert _variants(target) == [{"id": "user-variant", "body": {"user": "me"}}]
    state, _ = StateStore(env.paths, target).load()
    assert MODEL not in state.models


def test_filters_exclude_provider_and_min_providers(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    result = _run(
        env,
        target,
        FakeClient({MODEL: _two_providers()}),
        options=UpdateOptions(exclude_providers=["together"]),
    )
    # Only one provider remains; default min_providers=2 => no managed variants.
    assert result.config_changed is False
    assert _variants(target) == []

    result2 = _run(
        env,
        target,
        FakeClient({MODEL: _three_providers()}),
        settings=replace(Settings(), min_providers=2),
        options=UpdateOptions(exclude_providers=["together"]),
    )
    assert result2.config_changed is True
    ids = [v["id"] for v in _variants(target)]
    assert ids == ["Provider: Venice", "Provider: Morph", "Provider: Auto (OpenRouter)"]


def test_routing_options_allow_fallbacks_and_no_auto_variant(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        routing=RoutingSettings(allow_fallbacks=True, include_auto_variant=False),
        sort="name",
    )
    _run(env, target, FakeClient({MODEL: _two_providers()}), settings=settings)
    variants = _variants(target)
    assert [v["id"] for v in variants] == ["Provider: Together", "Provider: Venice"]
    assert all(v["body"]["provider"]["allow_fallbacks"] is True for v in variants)


def test_model_selection_modes_and_exclusions(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "deepseek/test-model": {},
        "qwen/test-model-2": {},
        "other/third-model": {}
      }
    }
  }
}
"""
    _write(target, text)
    endpoints = {
        MODEL: _two_providers(MODEL),
        MODEL2: _two_providers(MODEL2),
        "other/third-model": _two_providers("other/third-model"),
    }
    # Only explicitly selected model.
    _run(env, target, FakeClient(endpoints), options=UpdateOptions(cli_models=[MODEL]))
    assert _variants(target, MODEL)
    assert _variants(target, MODEL2) == []
    assert _variants(target, "other/third-model") == []

    # Settings models list restricts selection (only configured, allow_new_models False).
    settings = replace(Settings(), models=[MODEL2])
    result = _run(env, target, FakeClient(endpoints), settings=settings)
    assert _variants(target, MODEL2)
    assert _variants(target, "other/third-model") == []
    assert result.exit_code == 0

    # Exclude model pattern.
    _run(
        env,
        target,
        FakeClient(endpoints),
        settings=replace(Settings(), models=[]),
        options=UpdateOptions(exclude_models=["qwen/*"]),
    )
    assert _variants(target, "other/third-model")

    # Explicit unconfigured model requires --add-missing.
    with pytest.raises(ToolError, match="not configured"):
        _run(
            env,
            target,
            FakeClient({"new/model": _two_providers("new/model")}),
            options=UpdateOptions(cli_models=["new/model"]),
        )
    result_add = _run(
        env,
        target,
        FakeClient({"new/model": _two_providers("new/model")}),
        options=UpdateOptions(cli_models=["new/model"], add_missing=True),
    )
    assert result_add.config_changed is True
    assert _variants(target, "new/model")


def test_settings_models_with_allow_new_models_false_warns_and_skips(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(Settings(), models=["unconfigured/model"])
    result = _run(
        env,
        target,
        FakeClient({"unconfigured/model": _two_providers("unconfigured/model")}),
        settings=settings,
    )
    assert result.config_changed is False
    assert result.exit_code == 0
    result2 = _run(
        env,
        target,
        FakeClient({"unconfigured/model": _two_providers("unconfigured/model")}),
        settings=replace(Settings(), models=["unconfigured/model"], allow_new_models=True),
    )
    assert result2.config_changed is True
    assert _variants(target, "unconfigured/model")


def test_alias_model_entry_uses_modelID_for_api(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "my-alias": {"modelID": "deepseek/real-model", "name": "Alias"}
      }
    }
  }
}
"""
    _write(target, text)
    client = FakeClient({"deepseek/real-model": _two_providers("deepseek/real-model")})
    result = _run(env, target, client)
    assert result.exit_code == 0
    assert client.endpoint_calls == ["deepseek/real-model"]
    assert _variants(target, "my-alias")
    assert (
        ConfigDocument.load(target).data["providers"]["openrouter"]["models"]["my-alias"]["name"]
        == "Alias"
    )
    state, _ = StateStore(env.paths, target).load()
    assert state.models["my-alias"].api_model_id == "deepseek/real-model"


def test_free_only_updates_only_free_models(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "deepseek/test-model": {},
        "qwen/test-model-2": {}
      }
    }
  }
}
"""
    _write(target, text)
    endpoints = {
        MODEL: _two_providers(MODEL),
        MODEL2: _two_providers(MODEL2),
    }
    models = [
        make_model_info(MODEL, prompt="0", completion="0"),
        make_model_info(MODEL2, prompt="0.000001", completion="0.000002"),
    ]
    client = FakeClient(endpoints, models=models)
    result = _run(env, target, client, options=UpdateOptions(free_only=True))
    assert result.exit_code == 0
    assert _variants(target, MODEL)
    assert _variants(target, MODEL2) == []
    assert client.endpoint_calls == [MODEL]

    # If the model list cannot be fetched, the whole update fails safely without changes.
    before = target.read_bytes()
    failing_client = FakeClient(endpoints, models=NetworkError("no network"))
    with pytest.raises(NetworkError):
        _run(env, target, failing_client, options=UpdateOptions(free_only=True))
    assert target.read_bytes() == before


def test_filters_from_settings_applied(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    endpoints = make_endpoints(
        MODEL,
        make_endpoint(
            "venice/fp8", "Venice", prompt="0.000001", completion="0.000002", context_length=1000
        ),
        make_endpoint(
            "together/fp8",
            "Together",
            prompt="0.000001",
            completion="0.000002",
            context_length=100000,
            supported_parameters=["tools", "reasoning"],
        ),
        make_endpoint(
            "no-tools/fp8",
            "NoTools",
            prompt="0.000001",
            completion="0.000002",
            context_length=100000,
            supported_parameters=[],
        ),
    )
    settings = replace(
        Settings(), min_providers=1, filters=Filters(min_context=50000, require_tools=True)
    )
    _run(env, target, FakeClient({MODEL: endpoints}), settings=settings)
    ids = [v["id"] for v in _variants(target)]
    assert ids == ["Provider: Together", "Provider: Auto (OpenRouter)"]


def test_dry_run_diff_redacts_secrets(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    original = """{
  "providers": {
    "openrouter": {
      "settings": {"apiKey": "sk-or-v1-supersecret1234567890"},
      "headers": {"Authorization": "Bearer abcdefghijklmnop"},
      "models": {"deepseek/test-model": {}}
    },
    "acme": {
      "settings": {"apiKey": "sk-acme-secret-999999"},
      "environment": {"MY_TOKEN": "very-secret-value"}
    }
  },
  "mcp": {"servers": {"x": {"type": "remote", "url": "https://x", "headers": {"X-Api-Key": "header-secret-777"}}}}
}
"""
    _write(target, original)
    result = _run(
        env,
        target,
        FakeClient({MODEL: _two_providers()}),
        options=UpdateOptions(dry_run=True, show_diff=True),
    )
    diff = result.diff
    assert "Provider: Venice" in diff
    for secret in (
        "sk-or-v1-supersecret1234567890",
        "abcdefghijklmnop",
        "sk-acme-secret-999999",
        "very-secret-value",
        "header-secret-777",
    ):
        assert secret not in diff
    assert _read_text(target) == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_noninteractive_without_yes_refuses_and_interactive_decline_writes_nothing(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config_text()
    _write(target, original)
    client = FakeClient({MODEL: _two_providers()})
    with pytest.raises(ToolError, match="--yes"):
        _run(env, target, client, interactive=False, assume_yes=False)
    assert _read_text(target) == original
    printed: list[str] = []
    result = _run(
        env,
        target,
        client,
        interactive=True,
        assume_yes=False,
        input_fn=lambda _prompt: "n",
        print_fn=printed.append,
    )
    assert result.applied is False
    assert result.config_changed is True
    assert _read_text(target) == original
    assert not env.paths.backup_dir.exists()
    assert any(line.startswith("Model ") for line in printed)

    result_yes = _run(
        env,
        target,
        client,
        interactive=True,
        assume_yes=False,
        input_fn=lambda _prompt: "y",
        print_fn=lambda _: None,
    )
    assert result_yes.applied is True
    assert _variants(target)


def test_external_modification_during_update_aborts(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    external_text = _config_text(extra='  "external": true,')

    def mutate(_allow_stale: bool):
        target.write_text(external_text, encoding="utf-8", newline="")
        return _two_providers()

    client = FakeClient({MODEL: mutate})
    with pytest.raises(TransactionConflictError):
        _run(env, target, client)
    assert _read_text(target) == external_text
    assert _backups(env, target) == []
    state, _ = StateStore(env.paths, target).load()
    assert state.models == {}


def test_atomic_write_failure_leaves_original_and_state_unchanged(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config_text()
    _write(target, original)
    import opencode_provider_sync.recovery as recovery_module

    def failing_write(*_args, **_kwargs):
        raise TransactionError("simulated disk failure")

    monkeypatch.setattr(recovery_module, "atomic_write_bytes", failing_write)
    with pytest.raises(TransactionError):
        _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert _read_text(target) == original
    state, _ = StateStore(env.paths, target).load()
    assert state.models == {}
    assert len(_backups(env, target)) == 1  # pre-update backup exists, original intact


def test_state_save_failure_rolls_back_config(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config_text()
    _write(target, original)
    from opencode_provider_sync.state import StateStore as StoreClass

    def failing_save(self, _state):
        raise StateError("simulated state failure")

    monkeypatch.setattr(StoreClass, "save", failing_save)
    with pytest.raises(StateError):
        _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert _read_text(target) == original
    assert len(_backups(env, target)) == 1


def test_state_save_failure_on_new_file_preserves_created_config(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "new" / "opencode.jsonc"
    from opencode_provider_sync.state import StateStore as StoreClass

    def failing_save(self, _state):
        raise StateError("simulated state failure")

    monkeypatch.setattr(StoreClass, "save", failing_save)
    options = UpdateOptions(cli_models=[MODEL], add_missing=True)
    with pytest.raises(StateError):
        _run(env, target, FakeClient({MODEL: _two_providers()}), options=options)
    assert target.is_file()
    assert MODEL in _read_text(target)
    assert recovery_marker_path(env.paths, target).exists()
    assert not env.paths.backup_dir.exists()


def test_concurrent_lock_blocks_second_update(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    original = _config_text()
    _write(target, original)
    settings = replace(Settings(), lock_timeout_seconds=0.05)
    lock_path = env.paths.lock_file_for_target(target)
    with FileLock(lock_path, timeout=0.0):
        with pytest.raises(LockError):
            _run(env, target, FakeClient({MODEL: _two_providers()}), settings=settings)
    assert _read_text(target) == original
    result = _run(env, target, FakeClient({MODEL: _two_providers()}), settings=settings)
    assert result.applied is True


def test_update_missing_config_without_configured_models_creates_nothing(env: IsolatedEnv) -> None:
    target = env.project / "new" / "opencode.jsonc"
    result = _run(env, target, FakeClient({}))
    assert result.exit_code == 0
    assert result.config_changed is False
    assert not target.exists()
    assert not env.paths.backup_dir.exists()
    assert not StateStore(env.paths, target).path.exists()


def test_removed_model_entry_is_not_recreated_from_state(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    client = FakeClient({MODEL: _two_providers()})
    first = _run(env, target, client)
    assert first.applied is True
    assert _variants(target)
    # User removes the model entry and its model selector from OpenCode config.
    _write(target, '{\n  "theme": "my-theme"\n}\n')
    before = target.read_bytes()
    state_file = StateStore(env.paths, target).path
    state_before = state_file.read_bytes()

    second = _run(env, target, client)
    assert second.exit_code == 0
    assert second.config_changed is False
    assert target.read_bytes() == before
    assert state_file.read_bytes() == state_before
    # The tool must not silently add a model that is no longer configured in OpenCode.
    assert '"openrouter"' not in target.read_text(encoding="utf-8")


def test_full_update_preserves_utf8_bom_crlf_comments_and_env_refs(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    body = (
        "{\r\n"
        "  // top comment\r\n"
        '  "$schema": "https://opencode.ai/config.json",\r\n'
        f'  "model": "openrouter/{MODEL}",\r\n'
        '  "providers": {\r\n'
        '    "acme": {\r\n'
        '      "settings": {"apiKey": "{env:ACME_API_KEY}"},\r\n'
        '      "headers": {"Authorization": "Bearer {env:ACME_TOKEN}"},\r\n'
        '      "extra": {"keep": true,},\r\n'
        "    },\r\n"
        '    "openrouter": {\r\n'
        '      "settings": {"apiKey": "{env:OPENROUTER_API_KEY}"},\r\n'
        '      "models": {\r\n'
        f'        "{MODEL}": {{\r\n'
        '          "variants": [\r\n'
        "            // user reasoning variant\r\n"
        '            { "id": "high", "settings": {"reasoningEffort": "high"} },\r\n'
        "          ]\r\n"
        "        }\r\n"
        "      }\r\n"
        "    }\r\n"
        "  }\r\n"
        "}\r\n"
    )
    raw = codecs.BOM_UTF8 + body.encode("utf-8")
    target.write_bytes(raw)
    client = FakeClient({MODEL: _two_providers()})
    first = _run(env, target, client)
    assert first.applied is True
    updated = target.read_bytes()
    assert updated.startswith(codecs.BOM_UTF8)
    assert b"\r\n" in updated
    assert b"\n" not in updated.replace(b"\r\n", b"")
    text = updated.decode("utf-8-sig")
    assert "// top comment" in text
    assert "// user reasoning variant" in text
    assert "{env:ACME_API_KEY}" in text
    assert "Bearer {env:ACME_TOKEN}" in text
    assert "{env:OPENROUTER_API_KEY}" in text
    assert '"keep": true,' in text
    assert "Provider: Venice" in text
    backups = _backups(env, target)
    assert len(backups) == 1
    assert backups[0].path.read_bytes() == raw

    # Second run with identical data is fully idempotent, including mtime/bytes.
    mtime = target.stat().st_mtime_ns
    second = _run(env, target, client)
    assert second.config_changed is False
    assert target.read_bytes() == updated
    assert target.stat().st_mtime_ns == mtime
    assert len(_backups(env, target)) == 1


def test_corrupt_state_file_never_causes_overwrite(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    client = FakeClient({MODEL: _two_providers()})
    _run(env, target, client)
    state_file = StateStore(env.paths, target).path
    state_file.write_text("{corrupted state", encoding="utf-8")
    before = target.read_bytes()
    logged: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logged.append(record.getMessage())

    handler = Capture()
    logging.getLogger("opencode_provider_sync.sync").addHandler(handler)
    try:
        result = _run(env, target, client)
    finally:
        logging.getLogger("opencode_provider_sync.sync").removeHandler(handler)
    assert result.exit_code == 0
    assert result.config_changed is False
    assert target.read_bytes() == before
    # Existing variants are treated as user-owned conflicts because ownership is unknown.
    assert any("conflict" in line for line in result.conflicts)
    assert state_file.read_text(encoding="utf-8") == "{corrupted state"


def test_missing_target_is_built_from_snapshot_without_rereading(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "missing.jsonc"
    real_load = ConfigDocument.load
    calls: list[Path] = []

    def racing_load(path, *, strict: bool = True):
        resolved = Path(path)
        if not calls and resolved == target and not target.exists():
            target.write_text(
                '{"theme": "TEMP_USER_VALUE"}\n',
                encoding="utf-8",
            )
            calls.append(resolved)
            doc = real_load(path, strict=strict)
            target.unlink()
            return doc
        calls.append(resolved)
        return real_load(path, strict=strict)

    monkeypatch.setattr(ConfigDocument, "load", staticmethod(racing_load))
    result = _run(
        env,
        target,
        FakeClient({MODEL: _two_providers()}),
        options=UpdateOptions(cli_models=[MODEL], add_missing=True),
    )
    assert result.applied is True
    assert calls == []
    assert "TEMP_USER_VALUE" not in target.read_text(encoding="utf-8")


def test_state_snapshot_is_used_for_ownership(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config_text())
    client = FakeClient({MODEL: _two_providers()})
    first = _run(env, target, client)
    assert first.applied is True
    variants_before = _variants(target)
    config_before = target.read_bytes()
    store = StateStore(env.paths, target)
    saved_state, _ = store.load()
    empty_state = json.dumps({"schema": 1, "target": str(target), "models": {}}).encode("utf-8")
    store.path.write_bytes(empty_state)

    def stale_load(self: StateStore):
        return saved_state.copy(), []

    monkeypatch.setattr(StateStore, "load", stale_load)
    result = _run(env, target, FakeClient({}))
    assert result.applied is False
    assert _variants(target) == variants_before
    assert target.read_bytes() == config_before
    assert store.path.read_bytes() == empty_state


def test_invalid_tag_state_never_owns_or_overwrites_variant(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "deepseek/test-model": {
          "variants": [
            {
              "id": "Provider: Venice",
              "body": {"provider": {"only": ["venice/fp8"]}}
            }
          ]
        }
      }
    }
  }
}
"""
    _write(target, text)
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    for tag in ("", "other/fp8"):
        payload = {
            "schema": 1,
            "target": str(target),
            "models": {
                MODEL: {
                    "api_model_id": MODEL,
                    "variants": {
                        "Provider: Venice": {
                            "tag": tag,
                            "provider_name": "Venice",
                            "spec": {
                                "id": "Provider: Venice",
                                "body": {"provider": {"only": ["venice/fp8"]}},
                            },
                        }
                    },
                }
            },
        }
        state_bytes = (json.dumps(payload) + "\n").encode("utf-8")
        store.path.write_bytes(state_bytes)
        config_before = target.read_bytes()
        result = _run(env, target, FakeClient({}))
        assert result.applied is False
        assert target.read_bytes() == config_before
        assert store.path.read_bytes() == state_bytes
        assert [v["id"] for v in _variants(target)] == ["Provider: Venice"]


def test_manual_variant_with_id_only_state_is_not_removed(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "deepseek/test-model": {
          "variants": [{"id": "manual"}]
        }
      }
    }
  }
}
"""
    _write(target, text)
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    state_bytes = (
        json.dumps(
            {
                "schema": 1,
                "target": str(target),
                "models": {
                    MODEL: {
                        "api_model_id": MODEL,
                        "variants": {
                            "manual": {
                                "spec": {"id": "manual"},
                                "tag": "manual/fp8",
                                "provider_name": None,
                            }
                        },
                    }
                },
            }
        )
        + "\n"
    ).encode("utf-8")
    store.path.write_bytes(state_bytes)
    config_before = target.read_bytes()
    with pytest.raises(StateError, match="cannot be safely overwritten"):
        _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert target.read_bytes() == config_before
    assert store.path.read_bytes() == state_bytes
    assert _variants(target) == [{"id": "manual"}]


@pytest.mark.parametrize("with_allow_fallbacks", [True, False])
def test_d2_untrusted_manual_pin_preserves_variant_and_state(
    env: IsolatedEnv, with_allow_fallbacks: bool
) -> None:
    target = env.project / "opencode.jsonc"
    provider = {"only": ["mine/pin"]}
    if with_allow_fallbacks:
        provider["allow_fallbacks"] = False
    manual = {"id": "manual", "body": {"provider": provider}}
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{json.dumps(manual)}]}}\n'
        "  }}}\n"
        "}\n",
    )
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    state_payload = {
        "schema": 1,
        "target": str(target),
        "tool_version": "0.2.0",
        "models": {
            MODEL: {
                "api_model_id": MODEL,
                "variants": {
                    "manual": {
                        "tag": "mine/pin",
                        "provider_name": "Mine",
                        "spec": manual,
                    }
                },
            }
        },
    }
    state_bytes = (json.dumps(state_payload, indent=2) + "\n").encode("utf-8")
    store.path.write_bytes(state_bytes)
    config_before = target.read_bytes()
    with pytest.raises(StateError, match="cannot be safely overwritten"):
        _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert target.read_bytes() == config_before
    assert store.path.read_bytes() == state_bytes
    assert _variants(target) == [manual]
    assert not env.paths.backup_dir.exists()


@pytest.mark.parametrize("label", ["auto (openrouter)", "AUTO (OPENROUTER)"])
def test_f21_case_insensitive_auto_pin_preserves_variant_and_state(
    env: IsolatedEnv, label: str
) -> None:
    target = env.project / "opencode.jsonc"
    variant_id = f"Provider: {label}"
    manual = {
        "id": variant_id,
        "body": {"provider": {"only": ["mine/pin"], "allow_fallbacks": False}},
    }
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{json.dumps(manual)}]}}\n'
        "  }}}\n"
        "}\n",
    )
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    state_payload = {
        "schema": 1,
        "target": str(target),
        "tool_version": "0.2.0",
        "models": {
            MODEL: {
                "api_model_id": MODEL,
                "variants": {
                    variant_id: {
                        "tag": "mine/pin",
                        "provider_name": label,
                        "spec": manual,
                    }
                },
            }
        },
    }
    state_bytes = (json.dumps(state_payload, indent=2) + "\n").encode("utf-8")
    store.path.write_bytes(state_bytes)
    config_before = target.read_bytes()
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha"),
        make_endpoint("bravo/fp8", "Bravo"),
    )
    with pytest.raises(StateError, match="cannot be safely overwritten"):
        _run(env, target, FakeClient({MODEL: endpoints}))
    assert target.read_bytes() == config_before
    assert store.path.read_bytes() == state_bytes
    assert _variants(target) == [manual]
    assert not env.paths.backup_dir.exists()


@pytest.mark.parametrize(
    ("provider_name", "tag"),
    [("auto", "openrouter"), ("Auto", "OpenRouter")],
)
@pytest.mark.parametrize("reasoning", [False, True])
def test_b1_composite_auto_pin_preserves_variant_and_state(
    env: IsolatedEnv, provider_name: str, tag: str, reasoning: bool
) -> None:
    target = env.project / "opencode.jsonc"
    variant_id = f"Provider: {provider_name} ({tag})" + (" | High" if reasoning else "")
    manual: dict = {
        "id": variant_id,
        "body": {"provider": {"only": [tag], "allow_fallbacks": False}},
    }
    if reasoning:
        manual["settings"] = {"reasoning": {"effort": "high"}}
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{json.dumps(manual)}]}}\n'
        "  }}}\n"
        "}\n",
    )
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    state_payload = {
        "schema": 1,
        "target": str(target),
        "tool_version": "0.2.0",
        "models": {
            MODEL: {
                "api_model_id": MODEL,
                "variants": {
                    variant_id: {
                        "tag": tag,
                        "provider_name": provider_name,
                        "spec": manual,
                    }
                },
            }
        },
    }
    state_bytes = (json.dumps(state_payload, indent=2) + "\n").encode("utf-8")
    store.path.write_bytes(state_bytes)
    config_before = target.read_bytes()
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha"),
        make_endpoint("bravo/fp8", "Bravo"),
    )
    with pytest.raises(StateError, match="cannot be safely overwritten"):
        _run(env, target, FakeClient({MODEL: endpoints}))
    assert target.read_bytes() == config_before
    assert store.path.read_bytes() == state_bytes
    assert _variants(target) == [manual]
    assert not env.paths.backup_dir.exists()


def test_backup_failure_aborts_before_any_config_change(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config_text()
    _write(target, original)
    from opencode_provider_sync.backup import BackupManager as ManagerClass
    from opencode_provider_sync.errors import BackupError

    def failing_create(self, *args, **kwargs):
        raise BackupError("simulated backup failure")

    monkeypatch.setattr(ManagerClass, "create", failing_create)
    with pytest.raises(BackupError):
        _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert target.read_bytes() == original.encode("utf-8")
    state, _ = StateStore(env.paths, target).load()
    assert state.models == {}
    # No temporary files leaked into the config directory.
    assert [p.name for p in target.parent.iterdir()] == [target.name]


def test_cyrillic_and_space_paths(env: IsolatedEnv) -> None:
    target = env.project / "Тест Папка" / "opencode файл.jsonc"
    _write(target, _config_text())
    result = _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert result.applied is True
    assert _variants(target)
    assert _backups(env, target)
    state, _ = StateStore(env.paths, target).load()
    assert MODEL in state.models


def test_legacy_config_left_untouched(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = """{
  "provider": {
    "openrouter": {
      "models": {
        "deepseek/test-model": {"variants": {"Old": {"provider": {"only": ["old"]}}}}
      }
    }
  }
}
"""
    _write(target, text)
    result = _run(env, target, FakeClient({MODEL: _two_providers()}))
    assert result.exit_code == 0
    doc = ConfigDocument.load(target)
    assert doc.data["provider"]["openrouter"]["models"][MODEL]["variants"] == {
        "Old": {"provider": {"only": ["old"]}}
    }
    # Configured through legacy provider entry, updated in v2 providers entry.
    assert _variants(target)
