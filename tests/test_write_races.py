from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import opencode_provider_sync.transaction as transaction
from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import StateError, ToolError, TransactionConflictError
from opencode_provider_sync.settings import Settings
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import UpdateOptions, run_update
from opencode_provider_sync.transaction import atomic_write_bytes, take_snapshot

MODEL = "deepseek/test-model"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _two_providers(model: str = MODEL) -> list:
    return make_endpoints(
        model,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _run(
    env: IsolatedEnv,
    target: Path,
    client: FakeClient,
    options: UpdateOptions | None = None,
    settings: Settings | None = None,
):
    return run_update(
        target,
        "test",
        settings or Settings(),
        options or UpdateOptions(),
        env.paths,
        interactive=False,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=client,
    )


def _variants(target: Path, model: str = MODEL) -> list[dict]:
    doc = ConfigDocument.load(target)
    models = doc.openrouter_models_v2()
    if model not in models:
        return []
    variants = models[model].get("variants", [])
    return list(variants) if isinstance(variants, list) else []


def _model_payload(api_id: str = "a/b") -> dict:
    return {
        "api_model_id": api_id,
        "created_model_entry": False,
        "variants": {
            "Provider: Venice": {
                "tag": "venice/fp8",
                "provider_name": "Venice",
                "spec": {
                    "id": "Provider: Venice",
                    "body": {
                        "provider": {
                            "only": ["venice/fp8"],
                            "allow_fallbacks": False,
                        }
                    },
                },
            }
        },
    }


def test_state_requires_valid_schema_and_target_but_reads_schema_1(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    store = StateStore(isolated_env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    valid_model = _model_payload()

    store.path.write_text(
        json.dumps({"schema": 1, "models": {"a/b": valid_model}}), encoding="utf-8"
    )
    state, warnings = store.load()
    assert state.models == {}
    assert warnings and "target" in warnings[0].lower()

    store.path.write_text(
        json.dumps({"schema": True, "target": str(target), "models": {"a/b": valid_model}}),
        encoding="utf-8",
    )
    state, warnings = store.load()
    assert state.models == {}
    assert warnings and "format" in warnings[0].lower()

    store.path.write_text(
        json.dumps(
            {
                "schema": 1,
                "target": str(target),
                "tool_version": "0.2.0",
                "updated_at": "2026-12-16T08:00:00+00:00",
                "models": {"a/b": valid_model},
            }
        ),
        encoding="utf-8",
    )
    state, warnings = store.load()
    assert warnings == []
    assert state.models["a/b"].api_model_id == "a/b"
    assert set(state.models["a/b"].variants) == {"Provider: Venice"}


def test_state_rejects_invalid_key_api_and_spec_id(isolated_env: IsolatedEnv) -> None:
    target = isolated_env.project / "opencode.jsonc"
    store = StateStore(isolated_env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "target": str(target),
        "models": {
            "": {"api_model_id": "empty/key", "variants": {}},
            "missing-api": {"variants": {}},
            "empty-api": {"api_model_id": "", "variants": {}},
            "valid": {
                "api_model_id": "a/b",
                "variants": {
                    "Provider: Mismatched": {
                        "tag": "venice/fp8",
                        "provider_name": "Venice",
                        "spec": {"id": "Provider: Other", "body": {}},
                    },
                    "Provider: MissingSpecId": {
                        "tag": "venice/fp8",
                        "provider_name": "Venice",
                        "spec": {"body": {}},
                    },
                    "Provider: Good": {
                        "tag": "venice/fp8",
                        "provider_name": "Good",
                        "spec": {
                            "id": "Provider: Good",
                            "body": {
                                "provider": {
                                    "only": ["venice/fp8"],
                                    "allow_fallbacks": False,
                                }
                            },
                        },
                    },
                },
            },
        },
    }
    store.path.write_text(json.dumps(payload), encoding="utf-8")
    state, warnings = store.load()
    assert warnings
    assert "" not in state.models
    assert "missing-api" not in state.models
    assert "empty-api" not in state.models
    assert set(state.models["valid"].variants) == {"Provider: Good"}


def test_alias_model_id_change_does_not_claim_old_variants(isolated_env: IsolatedEnv) -> None:
    target = isolated_env.project / "opencode.jsonc"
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
    first = _run(
        isolated_env,
        target,
        FakeClient({"deepseek/real-model": _two_providers("deepseek/real-model")}),
    )
    assert first.applied
    old_variants = _variants(target, "my-alias")
    old_ids = {variant["id"] for variant in old_variants}
    assert old_ids == {
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    }

    updated_text = target.read_text(encoding="utf-8")
    changed = updated_text.replace("deepseek/real-model", "deepseek/other-model")
    assert changed != updated_text
    _write(target, changed)

    second_client = FakeClient(
        {
            "deepseek/other-model": make_endpoints(
                "deepseek/other-model",
                make_endpoint("morph", "Morph", prompt="0.000003", completion="0.000003"),
                make_endpoint("alpha/fp8", "Alpha", prompt="0.000004", completion="0.000004"),
            )
        }
    )
    second = _run(isolated_env, target, second_client)
    assert second.exit_code == 0
    variants_after = _variants(target, "my-alias")
    ids_after = [variant["id"] for variant in variants_after]
    for old_variant in old_variants:
        assert old_variant in variants_after
    assert any("different API model" in line for line in second.conflicts)
    assert any("Provider: Morph" in variant_id for variant_id in ids_after)

    state, warnings = StateStore(isolated_env.paths, target).load()
    assert warnings == []
    assert state.models["my-alias"].api_model_id == "deepseek/other-model"
    assert not old_ids & set(state.models["my-alias"].variants)


@pytest.mark.parametrize("mode", ["cli", "toml"])
def test_alias_key_conflict_refuses_add_missing_before_get_and_write(
    isolated_env: IsolatedEnv, mode: str
) -> None:
    target = isolated_env.project / f"alias-{mode}.jsonc"
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        '    "org/claimed": {"modelID": "deepseek/real-model"}\n'
        "  }}}\n"
        "}\n",
    )
    before = target.read_bytes()
    client = FakeClient({"org/claimed": _two_providers("org/claimed")})
    if mode == "cli":
        options = UpdateOptions(cli_models=["org/claimed"], add_missing=True)
        settings = Settings()
    else:
        options = UpdateOptions()
        settings = replace(Settings(), models=["org/claimed"], allow_new_models=True)
    with pytest.raises(ToolError, match="conflict"):
        _run(isolated_env, target, client, options=options, settings=settings)
    assert client.endpoint_calls == []
    assert target.read_bytes() == before
    assert not StateStore(isolated_env.paths, target).path.exists()


def test_reference_alias_conflict_refuses_before_get_and_write(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "alias-reference.jsonc"
    _write(
        target,
        "{\n"
        '  "model": "openrouter/org/claimed",\n'
        '  "providers": {"openrouter": {"models": {\n'
        '    "org/claimed": {"modelID": "deepseek/real-model"}\n'
        "  }}}\n"
        "}\n",
    )
    before = target.read_bytes()
    client = FakeClient(
        {
            "org/claimed": _two_providers("org/claimed"),
            "deepseek/real-model": _two_providers("deepseek/real-model"),
        }
    )
    with pytest.raises(ToolError, match="conflict"):
        _run(isolated_env, target, client)
    assert client.endpoint_calls == []
    assert target.read_bytes() == before
    assert not StateStore(isolated_env.paths, target).path.exists()


def test_atomic_write_rechecks_expected_between_replace_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text("original", encoding="utf-8")
    snap = take_snapshot(target)
    real_replace = transaction.os.replace
    attempts = [0]
    sleeps: list[float] = []

    def racing_replace(src, dst):
        attempts[0] += 1
        if attempts[0] == 1:
            target.write_text("external edit", encoding="utf-8")
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        return real_replace(src, dst)

    monkeypatch.setattr(transaction.os, "replace", racing_replace)
    with pytest.raises(TransactionConflictError):
        atomic_write_bytes(target, b"new", expected=snap, retry_delay=0.01, sleep=sleeps.append)
    assert attempts[0] == 1
    assert sleeps == [0.01]
    assert target.read_text(encoding="utf-8") == "external edit"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["opencode.jsonc"]


def test_atomic_write_retry_succeeds_when_expected_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text("original", encoding="utf-8")
    snap = take_snapshot(target)
    real_replace = transaction.os.replace
    attempts = [0]
    sleeps: list[float] = []

    def flaky_replace(src, dst):
        attempts[0] += 1
        if attempts[0] < 3:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        return real_replace(src, dst)

    monkeypatch.setattr(transaction.os, "replace", flaky_replace)
    atomic_write_bytes(target, b"new", expected=snap, retry_delay=0.1, sleep=sleeps.append)
    assert attempts[0] == 3
    assert sleeps == [0.1, 0.2]
    assert target.read_bytes() == b"new"


def test_state_failure_rollback_preserves_external_edit(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        f'  "model": "openrouter/{MODEL}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{}}\n'
        "  }}},\n"
        '  "theme": "my-theme"\n'
        "}\n",
    )
    from opencode_provider_sync.state import StateStore as StoreClass

    def failing_save(self, _state):
        Path(self.target).write_text("external edit", encoding="utf-8")
        raise StateError("simulated state failure")

    monkeypatch.setattr(StoreClass, "save", failing_save)
    with pytest.raises(StateError, match="rollback"):
        _run(isolated_env, target, FakeClient({MODEL: _two_providers()}))
    assert target.read_text(encoding="utf-8") == "external edit"
    assert not StateStore(isolated_env.paths, target).path.exists()


def test_programmatic_update_refuses_last_target_collision(
    isolated_env: IsolatedEnv,
) -> None:
    original = (
        "{\n"
        f'  "model": "openrouter/{MODEL}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{}}\n'
        "  }}}\n"
        "}\n"
    )
    target = isolated_env.paths.last_target_file
    _write(target, original)
    with pytest.raises(ToolError):
        _run(isolated_env, target, FakeClient({MODEL: _two_providers()}))
    assert target.read_text(encoding="utf-8") == original


def test_state_failure_on_new_target_does_not_delete_foreign_file(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = isolated_env.project / "new" / "opencode.jsonc"
    from opencode_provider_sync.state import StateStore as StoreClass

    def failing_save(self, _state):
        Path(self.target).write_text("foreign file", encoding="utf-8")
        raise StateError("simulated state failure")

    monkeypatch.setattr(StoreClass, "save", failing_save)
    options = UpdateOptions(cli_models=[MODEL], add_missing=True)
    with pytest.raises(StateError, match="rollback"):
        _run(
            isolated_env,
            target,
            FakeClient({MODEL: _two_providers()}),
            options=options,
        )
    assert target.read_text(encoding="utf-8") == "foreign file"
    assert not StateStore(isolated_env.paths, target).path.exists()
