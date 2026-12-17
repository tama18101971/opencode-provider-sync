from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import make_endpoint, make_endpoints
from opencode_provider_sync.errors import LockError
from opencode_provider_sync.paths import AppPaths, normalize_target_path, target_id
from opencode_provider_sync.settings import ReasoningSettings, RoutingSettings, Settings
from opencode_provider_sync.state import (
    FileLock,
    LastTargetStore,
    ModelRecord,
    StateStore,
    TargetState,
    VariantRecord,
    validate_backup_state_bytes,
    validate_state_bytes,
)
from opencode_provider_sync.variants import build_variant_specs, sanitize_label


def _state(target: str) -> TargetState:
    return TargetState(
        target=target,
        models={
            "a/b": ModelRecord(
                api_model_id="a/b",
                variants={
                    "Provider: Venice": VariantRecord(
                        tag="venice/fp8",
                        provider_name="Venice",
                        spec={
                            "id": "Provider: Venice",
                            "body": {
                                "provider": {
                                    "only": ["venice/fp8"],
                                    "allow_fallbacks": False,
                                }
                            },
                        },
                    )
                },
            )
        },
    )


def test_state_roundtrip_and_target_isolation(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    target = tmp_path / "opencode.jsonc"
    store = StateStore(paths, target)
    initial, warnings = store.load()
    assert initial.models == {} and warnings == []
    state = _state(str(target))
    store.save(state)
    loaded, warnings = store.load()
    assert warnings == []
    assert loaded.target == str(target)
    assert loaded.updated_at is not None
    assert loaded.models["a/b"].variants["Provider: Venice"].spec["id"] == "Provider: Venice"
    assert loaded.to_json()["schema"] == 1

    other_store = StateStore(paths, tmp_path / "other.jsonc")
    other, _ = other_store.load()
    assert other.models == {}


def test_corrupt_state_is_ignored_safely(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    target = tmp_path / "opencode.jsonc"
    store = StateStore(paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{not json", encoding="utf-8")
    state, warnings = store.load()
    assert state.models == {}
    assert warnings and "treated as user-owned" in warnings[0]

    store.path.write_text(
        json.dumps({"schema": 999, "target": str(target), "models": {}}), encoding="utf-8"
    )
    state, warnings = store.load()
    assert state.models == {} and warnings

    store.path.write_text(
        json.dumps({"schema": 1, "target": "C:/other/opencode.jsonc", "models": {}}),
        encoding="utf-8",
    )
    state, warnings = store.load()
    assert state.models == {} and warnings


def _valid_payload(target: str) -> dict:
    return {
        "schema": 1,
        "target": target,
        "tool_version": "0.2.0",
        "updated_at": "2026-12-17T00:00:00+00:00",
        "models": {
            "a/b": {
                "api_model_id": "a/b",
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
                    },
                    "Provider: Venice | High": {
                        "tag": "venice/fp8",
                        "provider_name": "Venice",
                        "spec": {
                            "id": "Provider: Venice | High",
                            "settings": {"reasoning": {"effort": "high"}},
                            "body": {
                                "provider": {
                                    "only": ["venice/fp8"],
                                    "allow_fallbacks": True,
                                    "require_parameters": True,
                                }
                            },
                        },
                    },
                    "Provider: Auto (OpenRouter)": {
                        "tag": None,
                        "provider_name": None,
                        "spec": {
                            "id": "Provider: Auto (OpenRouter)",
                            "body": {"provider": {"sort": "price"}},
                        },
                    },
                    "Provider: Auto (OpenRouter) | High": {
                        "tag": None,
                        "provider_name": None,
                        "spec": {
                            "id": "Provider: Auto (OpenRouter) | High",
                            "settings": {"reasoning": {"effort": "high"}},
                            "body": {"provider": {"sort": "price", "require_parameters": True}},
                        },
                    },
                },
            }
        },
    }


def test_strict_state_validation_accepts_auto_and_reasoning(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    payload = _valid_payload(str(target))
    data = (json.dumps(payload) + "\n").encode("utf-8")
    assert validate_state_bytes(data, target=target) is None
    assert validate_backup_state_bytes(data, target=target) is None

    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    store = StateStore(paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_bytes(data)
    state, warnings = store.load()
    assert warnings == []
    assert set(state.models["a/b"].variants) == set(payload["models"]["a/b"]["variants"])


def test_strict_state_validation_rejects_duplicate_relative_and_bad_variants(
    tmp_path: Path,
) -> None:
    target = tmp_path / "opencode.jsonc"
    good = _valid_payload(str(target))

    duplicate_model = json.dumps(good["models"]["a/b"])
    duplicate = (
        '{"schema": 1, "target": '
        + json.dumps(str(target))
        + ', "models": {"a/b": {"api_model_id": "a/b", "variants": {}, '
        + '"variants": '
        + duplicate_model
        + "}}}"
    ).encode("utf-8")

    relative_payload = _valid_payload("opencode.jsonc")
    relative_target = str(Path.cwd() / "opencode.jsonc")
    relative = (json.dumps(relative_payload) + "\n").encode("utf-8")

    empty_tag = _valid_payload(str(target))
    empty_tag["models"]["a/b"]["variants"]["Provider: Venice"]["tag"] = ""

    foreign_tag = _valid_payload(str(target))
    foreign_tag["models"]["a/b"]["variants"]["Provider: Venice"]["tag"] = "other/fp8"

    manual = _valid_payload(str(target))
    manual["models"]["a/b"]["variants"] = {
        "manual": {
            "tag": "manual/fp8",
            "provider_name": None,
            "spec": {"id": "manual"},
        }
    }

    cases = [
        (duplicate, target),
        (relative, relative_target),
        ((json.dumps(empty_tag) + "\n").encode("utf-8"), target),
        ((json.dumps(foreign_tag) + "\n").encode("utf-8"), target),
        ((json.dumps(manual) + "\n").encode("utf-8"), target),
    ]
    for data, expected_target in cases:
        assert validate_state_bytes(data, target=expected_target) is not None
        assert validate_backup_state_bytes(data, target=expected_target) is not None


def test_target_id_and_normalization() -> None:
    a = target_id("/tmp/Example/opencode.jsonc")
    b = target_id("/tmp/Example/opencode.jsonc")
    c = target_id("/tmp/Other/opencode.jsonc")
    assert a == b and a != c and len(a) == 16
    assert normalize_target_path("/tmp/a/../b") == normalize_target_path("/tmp/b")


def test_last_target_store(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    store = LastTargetStore(paths)
    assert store.load() is None
    store.save(tmp_path / "opencode.jsonc")
    assert store.load() == str((tmp_path / "opencode.jsonc").absolute())
    store.path.write_text("broken", encoding="utf-8")
    assert store.load() is None


def test_file_lock_blocks_second_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "locks" / "test.lock"
    first = FileLock(lock_path, timeout=0.0)
    first.acquire()
    try:
        second = FileLock(lock_path, timeout=0.05, poll_interval=0.01)
        with pytest.raises(LockError):
            second.acquire()
    finally:
        first.release()
    third = FileLock(lock_path, timeout=0.5)
    third.acquire()
    third.release()


def test_file_lock_blocks_another_process(tmp_path: Path) -> None:
    lock_path = tmp_path / "cross-process.lock"
    ready = tmp_path / "ready.flag"
    stop = tmp_path / "stop.flag"
    script = (
        "import pathlib, sys, time\n"
        "from opencode_provider_sync.state import FileLock\n"
        "lock = FileLock(pathlib.Path(sys.argv[1]), timeout=5)\n"
        "lock.acquire()\n"
        "pathlib.Path(sys.argv[2]).write_text('ready', encoding='utf-8')\n"
        "deadline = time.monotonic() + 10\n"
        "while not pathlib.Path(sys.argv[3]).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "lock.release()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path), str(ready), str(stop)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        if not ready.exists():
            stderr = ""
            if proc.poll() is not None and proc.stderr is not None:
                stderr = proc.stderr.read()
            pytest.fail(f"child process did not acquire the lock: {stderr}")
        contender = FileLock(lock_path, timeout=0.05, poll_interval=0.01)
        with pytest.raises(LockError):
            contender.acquire()
    finally:
        stop.write_text("stop", encoding="utf-8")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 0
    after = FileLock(lock_path, timeout=1.0)
    after.acquire()
    after.release()


def _state_payload_from_specs(target: Path, specs: list) -> dict:
    return {
        "schema": 1,
        "target": str(target),
        "tool_version": "0.2.0",
        "models": {
            "a/b": {
                "api_model_id": "a/b",
                "created_model_entry": False,
                "variants": {
                    spec.id: {
                        "tag": spec.tag,
                        "provider_name": spec.provider_name,
                        "spec": spec.to_config(),
                    }
                    for spec in specs
                },
            }
        },
    }


def _single_variant_payload(
    target: Path,
    *,
    variant_id: str,
    tag: str | None,
    provider_name: str | None,
    spec: dict,
) -> dict:
    return {
        "schema": 1,
        "target": str(target),
        "models": {
            "a/b": {
                "api_model_id": "a/b",
                "variants": {
                    variant_id: {
                        "tag": tag,
                        "provider_name": provider_name,
                        "spec": spec,
                    }
                },
            }
        },
    }


def test_d2_generated_variants_are_accepted_by_common_validator(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    basic = make_endpoints(
        "a/b",
        make_endpoint("venice/fp8", "Venice"),
        make_endpoint("together/fp8", "Together"),
    )
    same_names = make_endpoints(
        "a/b",
        make_endpoint("fireworks/fp8", "Fireworks"),
        make_endpoint("fireworks/turbo", "Fireworks"),
    )
    long_names = make_endpoints(
        "a/b",
        make_endpoint("long/a", "  Long#Provider \n" + "x" * 90),
        make_endpoint("long/b", "  Long#Provider \n" + "x" * 90),
    )
    long_tags = make_endpoints(
        "a/b",
        make_endpoint("t" * 90, "Collision"),
        make_endpoint("t" * 89 + "u", "Collision"),
    )
    cases = [
        (basic, Settings()),
        (basic, replace(Settings(), routing=RoutingSettings(allow_fallbacks=True))),
        (
            basic,
            replace(Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="high")),
        ),
        (
            basic,
            replace(
                Settings(),
                routing=RoutingSettings(allow_fallbacks=True),
                reasoning=ReasoningSettings(
                    mode="matrix", default_effort="high", efforts=["low", "max"]
                ),
            ),
        ),
        (same_names, Settings()),
        (long_names, Settings()),
        (long_tags, Settings()),
    ]
    for endpoints, settings in cases:
        specs = build_variant_specs(endpoints, settings)
        assert specs
        payload = _state_payload_from_specs(target, specs)
        data = (json.dumps(payload) + "\n").encode("utf-8")
        assert validate_state_bytes(data, target=target) is None
        assert validate_backup_state_bytes(data, target=target) is None
        store = StateStore(paths, target)
        loaded, warnings = store.load_bytes(data, exists=True)
        assert warnings == []
        assert set(loaded.models["a/b"].variants) == {spec.id for spec in specs}


def test_d2_v020_generated_labels_are_accepted(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    provider_name = "Legacy Provider " + "z" * 70
    tag = "legacy/fp8"
    base = sanitize_label(provider_name, fallback=tag, max_length=60)
    legacy_label = sanitize_label(f"{base} ({tag})", fallback=tag, max_length=80)
    variant_id = f"Provider: {legacy_label} | High"
    payload = _single_variant_payload(
        target,
        variant_id=variant_id,
        tag=tag,
        provider_name=provider_name,
        spec={
            "id": variant_id,
            "settings": {"reasoning": {"effort": "high"}},
            "body": {
                "provider": {
                    "only": [tag],
                    "allow_fallbacks": True,
                    "require_parameters": True,
                }
            },
        },
    )
    data = (json.dumps(payload) + "\n").encode("utf-8")
    assert validate_state_bytes(data, target=target) is None
    assert validate_backup_state_bytes(data, target=target) is None


def test_d2_impossible_manual_pin_and_structure_are_rejected(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    pin_body = {
        "provider": {"only": ["mine/pin"], "allow_fallbacks": False},
    }
    payloads = [
        _single_variant_payload(
            target,
            variant_id="manual",
            tag="mine/pin",
            provider_name="Mine",
            spec={"id": "manual", "body": pin_body},
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Venice",
            tag="venice/fp8",
            provider_name="Venice",
            spec={"id": "Provider: Venice", "body": {"provider": {"only": ["venice/fp8"]}}},
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Venice",
            tag="venice/fp8",
            provider_name="Venice",
            spec={
                "id": "Provider: Venice",
                "body": {"provider": {"only": ["venice/fp8"], "allow_fallbacks": "false"}},
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Venice",
            tag="venice/fp8",
            provider_name="Venice",
            spec={
                "id": "Venice",
                "body": {"provider": {"only": ["venice/fp8"], "allow_fallbacks": False}},
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Other",
            tag="venice/fp8",
            provider_name="Venice",
            spec={
                "id": "Provider: Other",
                "body": {"provider": {"only": ["venice/fp8"], "allow_fallbacks": False}},
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Venice",
            tag="venice/fp8",
            provider_name="Venice",
            spec={
                "id": "Provider: Venice",
                "body": {
                    "provider": {
                        "only": ["other/fp8"],
                        "allow_fallbacks": False,
                    }
                },
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Venice",
            tag="venice/fp8",
            provider_name="Venice",
            spec={
                "id": "Provider: Venice",
                "body": {
                    "provider": {
                        "only": ["venice/fp8"],
                        "allow_fallbacks": False,
                        "require_parameters": True,
                    }
                },
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Venice | High",
            tag="venice/fp8",
            provider_name="Venice",
            spec={
                "id": "Provider: Venice | High",
                "settings": {"reasoning": {"effort": "high"}},
                "body": {
                    "provider": {
                        "only": ["venice/fp8"],
                        "allow_fallbacks": True,
                    }
                },
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Venice | High",
            tag="venice/fp8",
            provider_name="Venice",
            spec={
                "id": "Provider: Venice | High",
                "settings": {"reasoning": {"effort": "low"}},
                "body": {
                    "provider": {
                        "only": ["venice/fp8"],
                        "allow_fallbacks": False,
                    }
                },
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Venice | Turbo",
            tag="venice/fp8",
            provider_name="Venice",
            spec={
                "id": "Provider: Venice | Turbo",
                "settings": {"reasoning": {"effort": "turbo"}},
                "body": {
                    "provider": {
                        "only": ["venice/fp8"],
                        "allow_fallbacks": False,
                    }
                },
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Auto (OpenRouter)",
            tag="venice/fp8",
            provider_name=None,
            spec={
                "id": "Provider: Auto (OpenRouter)",
                "body": {"provider": {"sort": "price"}},
            },
        ),
        _single_variant_payload(
            target,
            variant_id="Provider: Auto (OpenRouter) | High",
            tag=None,
            provider_name=None,
            spec={
                "id": "Provider: Auto (OpenRouter) | High",
                "settings": {"reasoning": {"effort": "high"}},
                "body": {"provider": {"sort": "price"}},
            },
        ),
    ]
    for payload in payloads:
        data = (json.dumps(payload) + "\n").encode("utf-8")
        assert validate_state_bytes(data, target=target) is not None
        assert validate_backup_state_bytes(data, target=target) is not None
        store = StateStore(paths, target)
        loaded, warnings = store.load_bytes(data, exists=True)
        assert warnings
        assert loaded.models == {}


@pytest.mark.parametrize(
    "label",
    ["auto (openrouter)", "AUTO (OPENROUTER)", "Auto (openrouter)", "aUtO (OpEnRoUtEr)"],
)
@pytest.mark.parametrize("reasoning", [False, True])
def test_f21_reserved_auto_base_label_is_rejected_case_insensitively(
    tmp_path: Path, label: str, reasoning: bool
) -> None:
    target = tmp_path / "opencode.jsonc"
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    variant_id = f"Provider: {label}" + (" | High" if reasoning else "")
    spec: dict = {
        "id": variant_id,
        "body": {"provider": {"only": ["mine/pin"], "allow_fallbacks": False}},
    }
    if reasoning:
        spec["settings"] = {"reasoning": {"effort": "high"}}
    payload = _single_variant_payload(
        target,
        variant_id=variant_id,
        tag="mine/pin",
        provider_name=label,
        spec=spec,
    )
    data = (json.dumps(payload) + "\n").encode("utf-8")
    assert validate_state_bytes(data, target=target) is not None
    assert validate_backup_state_bytes(data, target=target) is not None
    store = StateStore(paths, target)
    loaded, warnings = store.load_bytes(data, exists=True)
    assert warnings
    assert loaded.models == {}


@pytest.mark.parametrize(
    ("variant_id", "reasoning"),
    [
        ("Provider: auto (openrouter)", False),
        ("Provider: AUTO (OPENROUTER)", False),
        ("Provider: auto (openrouter) | High", True),
        ("Provider: AUTO (OPENROUTER) | high", True),
    ],
)
def test_f21_auto_id_case_variants_are_rejected(
    tmp_path: Path, variant_id: str, reasoning: bool
) -> None:
    target = tmp_path / "opencode.jsonc"
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    provider: dict = {"sort": "price"}
    spec: dict = {"id": variant_id, "body": {"provider": provider}}
    if reasoning:
        provider["require_parameters"] = True
        spec["settings"] = {"reasoning": {"effort": "high"}}
    payload = _single_variant_payload(
        target,
        variant_id=variant_id,
        tag=None,
        provider_name=None,
        spec=spec,
    )
    data = (json.dumps(payload) + "\n").encode("utf-8")
    assert validate_state_bytes(data, target=target) is not None
    assert validate_backup_state_bytes(data, target=target) is not None
    loaded, warnings = StateStore(paths, target).load_bytes(data, exists=True)
    assert warnings
    assert loaded.models == {}


@pytest.mark.parametrize(
    ("provider_name", "tag"),
    [("auto", "openrouter"), ("Auto", "OpenRouter")],
)
@pytest.mark.parametrize("reasoning", [False, True])
def test_b1_composite_auto_label_is_rejected_case_insensitively(
    tmp_path: Path, provider_name: str, tag: str, reasoning: bool
) -> None:
    target = tmp_path / "opencode.jsonc"
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    variant_id = f"Provider: {provider_name} ({tag})" + (" | High" if reasoning else "")
    spec: dict = {
        "id": variant_id,
        "body": {"provider": {"only": [tag], "allow_fallbacks": False}},
    }
    if reasoning:
        spec["settings"] = {"reasoning": {"effort": "high"}}
    payload = _single_variant_payload(
        target,
        variant_id=variant_id,
        tag=tag,
        provider_name=provider_name,
        spec=spec,
    )
    data = (json.dumps(payload) + "\n").encode("utf-8")
    assert validate_state_bytes(data, target=target) is not None
    assert validate_backup_state_bytes(data, target=target) is not None
    loaded, warnings = StateStore(paths, target).load_bytes(data, exists=True)
    assert warnings
    assert loaded.models == {}


@pytest.mark.parametrize("reasoning", [False, True])
def test_b1_generated_auto_composite_conflict_suffix_is_accepted(
    tmp_path: Path, reasoning: bool
) -> None:
    target = tmp_path / "opencode.jsonc"
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    endpoints = make_endpoints(
        "a/b",
        make_endpoint("openrouter", "auto"),
        make_endpoint("openrouter-other", "auto"),
    )
    settings = (
        replace(Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="high"))
        if reasoning
        else Settings()
    )
    specs = build_variant_specs(endpoints, settings)
    ids = {spec.id for spec in specs}
    expected_pinned = "Provider: auto (openrouter) 2" + (" | High" if reasoning else "")
    expected_auto = "Provider: Auto (OpenRouter)" + (" | High" if reasoning else "")
    assert expected_pinned in ids
    assert expected_auto in ids
    payload = _state_payload_from_specs(target, specs)
    data = (json.dumps(payload) + "\n").encode("utf-8")
    assert validate_state_bytes(data, target=target) is None
    assert validate_backup_state_bytes(data, target=target) is None
    loaded, warnings = StateStore(paths, target).load_bytes(data, exists=True)
    assert warnings == []
    assert set(loaded.models["a/b"].variants) == ids


def test_f21_generator_output_for_auto_like_names_is_accepted(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    auto_named = make_endpoints(
        "a/b",
        make_endpoint("mine/pin", "auto (openrouter)"),
        make_endpoint("other/fp8", "Other"),
    )
    mixed = make_endpoints(
        "a/b",
        make_endpoint("mine/pin", "AUTO (OPENROUTER)"),
        make_endpoint("other/fp8", "Other"),
    )
    duplicate_auto = make_endpoints(
        "a/b",
        make_endpoint("mine/pin", "auto (openrouter)"),
        make_endpoint("other/fp8", "auto (openrouter)"),
    )
    suffixed_name = make_endpoints(
        "a/b",
        make_endpoint("mine/pin", "Auto (OpenRouter) | High"),
        make_endpoint("other/fp8", "Other"),
    )
    cases = [
        (auto_named, Settings(), ("(mine/pin)",)),
        (mixed, Settings(), ("(mine/pin)",)),
        (duplicate_auto, Settings(), ("(mine/pin)",)),
        (suffixed_name, Settings(), ("Auto (OpenRouter) | High",)),
        (
            auto_named,
            replace(Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="high")),
            ("(mine/pin)", " | High"),
        ),
        (
            auto_named,
            replace(
                Settings(),
                routing=RoutingSettings(allow_fallbacks=True),
                reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
            ),
            ("(mine/pin)", " | High"),
        ),
    ]
    for endpoints, settings, expected_fragments in cases:
        specs = build_variant_specs(endpoints, settings)
        ids = {spec.id for spec in specs}
        assert any("Auto (OpenRouter)" in item for item in ids)
        pinned = next(spec for spec in specs if spec.tag == "mine/pin" and not spec.is_auto)
        for fragment in expected_fragments:
            assert fragment in pinned.id
        if settings.reasoning.mode == "disabled":
            assert "Provider: Auto (OpenRouter)" in ids
        else:
            assert "Provider: Auto (OpenRouter) | High" in ids
        payload = _state_payload_from_specs(target, specs)
        data = (json.dumps(payload) + "\n").encode("utf-8")
        assert validate_state_bytes(data, target=target) is None
        assert validate_backup_state_bytes(data, target=target) is None
        loaded, warnings = StateStore(paths, target).load_bytes(data, exists=True)
        assert warnings == []
        assert set(loaded.models["a/b"].variants) == ids
