from __future__ import annotations

import codecs
import json
from pathlib import Path

import pytest

from opencode_provider_sync.config import (
    ConfigDocument,
    check_config_structure,
    detect_codec,
    openrouter_model_map,
)
from opencode_provider_sync.errors import ConfigConflictError, ConfigError, JsoncError


def _desired(label: str = "Venice", tag: str = "venice/fp8") -> list[dict[str, object]]:
    return [
        {
            "id": f"Provider: {label}",
            "body": {"provider": {"only": [tag], "allow_fallbacks": False}},
        }
    ]


def test_load_valid_json_and_jsonc(tmp_path: Path) -> None:
    json_path = tmp_path / "opencode.json"
    json_path.write_text('{"model": "openrouter/a/b"}', encoding="utf-8")
    assert ConfigDocument.load(json_path).data["model"] == "openrouter/a/b"

    jsonc_path = tmp_path / "opencode.jsonc"
    jsonc_path.write_text('{\n  // comment\n  "model": "openrouter/a/b",\n}', encoding="utf-8")
    assert ConfigDocument.load(jsonc_path).data == {"model": "openrouter/a/b"}


def test_corrupted_config_raises_config_error(tmp_path: Path) -> None:
    path = tmp_path / "opencode.jsonc"
    path.write_text('{"providers": {', encoding="utf-8")
    with pytest.raises(ConfigError):
        ConfigDocument.load(path)
    from opencode_provider_sync.jsonc import parse

    with pytest.raises(JsoncError):
        parse('{"providers": {')


def test_missing_config_document(tmp_path: Path) -> None:
    path = tmp_path / "missing.jsonc"
    doc = ConfigDocument.load(path)
    assert doc.exists is False
    assert doc.data == {}
    assert doc.ast is None
    assert doc.get_variant_info("a/b").model_exists is False


def test_structural_validation_errors() -> None:
    assert check_config_structure([])[0].startswith("Configuration root")
    assert check_config_structure({"providers": []})
    assert check_config_structure({"providers": {"openrouter": {"models": []}}})
    assert check_config_structure(
        {"providers": {"openrouter": {"models": {"a/b": {"variants": {}}}}}}
    )
    assert check_config_structure(
        {"providers": {"openrouter": {"models": {"a/b": {"variants": [{"id": ""}]}}}}}
    )
    assert check_config_structure(
        {"providers": {"openrouter": {"models": {"a/b": {"variants": [{"id": "x"}, {"id": "x"}]}}}}}
    )
    assert check_config_structure(
        {"providers": {"openrouter": {"models": {"a/b": {"variants": [{"id": "x", "body": []}]}}}}}
    )
    assert (
        check_config_structure(
            {"providers": {"openrouter": {"models": {"a/b": {"variants": [{"id": "x"}]}}}}}
        )
        == []
    )
    # Legacy object variants are allowed and untouched.
    assert (
        check_config_structure(
            {"provider": {"openrouter": {"models": {"a/b": {"variants": {"Venice": {}}}}}}}
        )
        == []
    )
    # Third-party provider configurations are preserved verbatim and not inspected.
    assert (
        check_config_structure(
            {
                "providers": {
                    "acme": {
                        "models": {"custom": {"variants": {"custom-shape": True}}, "extra": 1}
                    },
                    "openrouter": {"models": {"a/b": {"variants": [{"id": "x"}]}}},
                }
            }
        )
        == []
    )


def test_strict_load_rejects_invalid_variants_structure(tmp_path: Path) -> None:
    path = tmp_path / "opencode.jsonc"
    path.write_text(
        '{"providers": {"openrouter": {"models": {"a/b": {"variants": {"Venice": {}}}}}}}',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="variants must be an array"):
        ConfigDocument.load(path, strict=True)
    doc = ConfigDocument.load(path, strict=False)
    assert check_config_structure(doc.data)


def test_update_preserves_all_unrelated_settings_and_user_variants() -> None:
    original = """{
  // user comment at top
  "$schema": "https://opencode.ai/config.json",
  "model": "openrouter/deepseek/model-x",
  "disabled_providers": ["anthropic"],
  "enabled_providers": ["openrouter", "acme"],
  "theme": "custom-theme", // unknown UI field
  "providers": {
    "acme": {
      "apiKey": "sk-secret,}",
      "models": {"custom": {"name": "Custom"}}
    },
    "openrouter": {
      "settings": {"apiKey": "sk-or-v1-secret", "baseURL": "https://openrouter.ai/api/v1"},
      "models": {
        "deepseek/model-x": {
          "limit": {"context": 100000, "output": 8000,},
          "capabilities": {"reasoning": {"supported": true, "effort": ["low", "high"]}},
          "variants": [
            // user variant stays exactly as written
            { "id": "high", "settings": {"reasoningEffort": "high"} },
            { "id": "my-custom", "body": {"user": "me"} },
          ],
        },
      },
    },
  },
  "mcp": {"servers": {"local": {"type": "local", "command": ["python", "-m", "x"]}}},
  "agents": {"reviewer": {"model": "openrouter/deepseek/model-x", "prompt": "review"}},
  "plugins": ["some-plugin"],
}
"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(original, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        info = doc.get_variant_info("deepseek/model-x")
        assert [item.id for item in info.items] == ["high", "my-custom"]
        user_items = info.items
        new_text = doc.build_model_variants_update(
            "deepseek/model-x",
            set(),
            _desired(),
            keep_items=user_items,
        )
        new_doc = doc.with_text(new_text)
        entry = new_doc.data["providers"]["openrouter"]["models"]["deepseek/model-x"]
        assert entry["variants"] == [
            {"id": "high", "settings": {"reasoningEffort": "high"}},
            {"id": "my-custom", "body": {"user": "me"}},
            {
                "id": "Provider: Venice",
                "body": {"provider": {"only": ["venice/fp8"], "allow_fallbacks": False}},
            },
        ]
        # Everything else is preserved semantically and unknown fields remain.
        assert new_doc.data["providers"]["acme"]["apiKey"] == "sk-secret,}"
        assert new_doc.data["providers"]["openrouter"]["settings"]["apiKey"] == "sk-or-v1-secret"
        assert new_doc.data["disabled_providers"] == ["anthropic"]
        assert new_doc.data["enabled_providers"] == ["openrouter", "acme"]
        assert new_doc.data["theme"] == "custom-theme"
        assert new_doc.data["mcp"]["servers"]["local"]["type"] == "local"
        assert new_doc.data["agents"]["reviewer"]["prompt"] == "review"
        assert new_doc.data["plugins"] == ["some-plugin"]
        assert entry["capabilities"]["reasoning"]["effort"] == ["low", "high"]
        # User variant raw text and comments are preserved.
        assert '{ "id": "high", "settings": {"reasoningEffort": "high"} }' in new_text
        assert '{ "id": "my-custom", "body": {"user": "me"} }' in new_text
        assert "// user comment at top" in new_text
        assert "// user variant stays exactly as written" in new_text
        assert '"limit": {"context": 100000, "output": 8000,}' in new_text


def test_update_removes_only_managed_items_and_keeps_comments() -> None:
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "a/b": {
          "variants": [
            {
              "id": "Provider: Old",
              "body": {"provider": {"only": ["old"], "allow_fallbacks": false}}
            },
            // keep this user comment
            {
              "id": "user",
              "body": {"user": "x"}
            },
          ]
        }
      }
    }
  }
}
"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(text, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        info = doc.get_variant_info("a/b")
        user = [item for item in info.items if item.id == "user"]
        new_text = doc.build_model_variants_update(
            "a/b", {"Provider: Old"}, _desired("New", "new"), keep_items=user
        )
        new_doc = doc.with_text(new_text)
        entry = new_doc.data["providers"]["openrouter"]["models"]["a/b"]["variants"]
        assert [v["id"] for v in entry] == ["user", "Provider: New"]
        assert "// keep this user comment" in new_text
        assert "Provider: Old" not in new_text


def test_comment_inside_removed_managed_item_is_preserved() -> None:
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "a/b": {
          "variants": [
            {
              // important note
              "id": "Provider: Old",
              "body": {"provider": {"only": ["old"], "allow_fallbacks": false}}
            },
            {"id": "user"}
          ]
        }
      }
    }
  }
}
"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(text, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        info = doc.get_variant_info("a/b")
        user = [item for item in info.items if item.id == "user"]
        new_text = doc.build_model_variants_update("a/b", {"Provider: Old"}, [], keep_items=user)
        new_doc = doc.with_text(new_text)
        assert new_doc.data["providers"]["openrouter"]["models"]["a/b"]["variants"] == [
            {"id": "user"}
        ]
        assert "// important note" in new_text


def test_insert_variants_when_model_exists_without_variants() -> None:
    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "a/b": {
          "name": "Custom name" // keep
        }
      }
    }
  }
}"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(text, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        new_text = doc.build_model_variants_update("a/b", set(), _desired())
        new_doc = doc.with_text(new_text)
        assert new_doc.data["providers"]["openrouter"]["models"]["a/b"]["name"] == "Custom name"
        assert [
            v["id"] for v in new_doc.data["providers"]["openrouter"]["models"]["a/b"]["variants"]
        ] == ["Provider: Venice"]
        assert "// keep" in new_text


def test_insert_variants_into_empty_array_preserves_comments() -> None:
    import tempfile

    text = """{
  "providers": {
    "openrouter": {
      "models": {
        "a/b": {
          "variants": [
            // intentionally empty before first sync
          ]
        }
      }
    }
  }
}
"""
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(text, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        assert doc.get_variant_info("a/b").variants_is_array is True
        new_text = doc.build_model_variants_update("a/b", set(), _desired(), keep_items=[])
        new_doc = doc.with_text(new_text)
        assert [
            v["id"] for v in new_doc.data["providers"]["openrouter"]["models"]["a/b"]["variants"]
        ] == ["Provider: Venice"]
        assert "// intentionally empty before first sync" in new_text


def test_insert_variants_into_single_line_model_object_with_existing_member() -> None:
    import tempfile

    text = '{"providers": {"openrouter": {"models": {"a/b": {"name": "Single", "limit": {"context": 1000}}}}}}'
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(text, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        new_text = doc.build_model_variants_update("a/b", set(), _desired(), keep_items=[])
        new_doc = doc.with_text(new_text)
        entry = new_doc.data["providers"]["openrouter"]["models"]["a/b"]
        assert entry["name"] == "Single"
        assert entry["limit"] == {"context": 1000}
        assert [v["id"] for v in entry["variants"]] == ["Provider: Venice"]


def test_insert_missing_model_and_missing_containers() -> None:
    import tempfile

    variants_fragment = """{
  "providers": {
    "openrouter": {
      "models": {
        "a/b": {
          "limit": {"context": 1000}
        }
      }
    }
  }
}"""
    with tempfile.TemporaryDirectory() as td:
        # Missing model inside existing models.
        path = Path(td) / "one.jsonc"
        path.write_text(variants_fragment, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        new_doc = doc.with_text(doc.build_model_variants_update("c/d", set(), _desired()))
        assert (
            new_doc.data["providers"]["openrouter"]["models"]["c/d"]["variants"][0]["id"]
            == "Provider: Venice"
        )
        assert new_doc.data["providers"]["openrouter"]["models"]["a/b"] == {
            "limit": {"context": 1000}
        }

        # Missing providers entirely.
        path2 = Path(td) / "two.jsonc"
        path2.write_text('{\n  "model": "openrouter/a/b"\n}\n', encoding="utf-8", newline="")
        doc2 = ConfigDocument.load(path2)
        new_doc2 = doc2.with_text(doc2.build_model_variants_update("a/b", set(), _desired()))
        assert new_doc2.data["model"] == "openrouter/a/b"
        assert (
            new_doc2.data["providers"]["openrouter"]["models"]["a/b"]["variants"][0]["id"]
            == "Provider: Venice"
        )

        # Existing empty providers object.
        path3 = Path(td) / "three.jsonc"
        path3.write_text('{"providers": {}, "other": 1}', encoding="utf-8", newline="")
        doc3 = ConfigDocument.load(path3)
        new_doc3 = doc3.with_text(doc3.build_model_variants_update("a/b", set(), _desired()))
        assert new_doc3.data["other"] == 1
        assert new_doc3.data["providers"]["openrouter"]["models"]["a/b"]["variants"]

        # Existing empty models object inside openrouter.
        path4 = Path(td) / "four.jsonc"
        path4.write_text(
            '{\n  "providers": {\n    "openrouter": {\n      "models": {}\n    }\n  }\n}\n',
            encoding="utf-8",
            newline="",
        )
        doc4 = ConfigDocument.load(path4)
        new_doc4 = doc4.with_text(doc4.build_model_variants_update("a/b", set(), _desired()))
        assert new_doc4.data["providers"]["openrouter"]["models"]["a/b"]["variants"]

        # Single-line objects.
        path5 = Path(td) / "five.jsonc"
        path5.write_text(
            '{"providers": {"openrouter": {"models": {"a/b": {}}}}}', encoding="utf-8", newline=""
        )
        doc5 = ConfigDocument.load(path5)
        new_doc5 = doc5.with_text(doc5.build_model_variants_update("a/b", set(), _desired()))
        assert new_doc5.data["providers"]["openrouter"]["models"]["a/b"]["variants"]


def test_legacy_provider_variants_are_left_untouched() -> None:
    import tempfile

    text = """{
  "providers": {"openrouter": {"models": {"a/b": {}}}},
  "provider": {
    "openrouter": {
      "models": {
        "a/b": {"variants": {"Auto (OpenRouter)": {"provider": {"sort": "price"}}}}
      }
    }
  }
}"""
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(text, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        assert doc.has_legacy_provider_variants() == ["a/b"]
        new_doc = doc.with_text(doc.build_model_variants_update("a/b", set(), _desired()))
        assert new_doc.data["provider"]["openrouter"]["models"]["a/b"]["variants"] == {
            "Auto (OpenRouter)": {"provider": {"sort": "price"}}
        }
        assert (
            new_doc.data["providers"]["openrouter"]["models"]["a/b"]["variants"][0]["id"]
            == "Provider: Venice"
        )


def test_refuses_to_overwrite_non_array_variants() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(
            '{"providers": {"openrouter": {"models": {"a/b": {"variants": {"user": {}}}}}}}',
            encoding="utf-8",
            newline="",
        )
        doc = ConfigDocument.load(path, strict=False)
        info = doc.get_variant_info("a/b")
        assert info.variants_present is True
        assert info.variants_is_array is False
        with pytest.raises(ConfigConflictError):
            doc.build_model_variants_update("a/b", set(), _desired())
        # Non-object containers are never overwritten.
        path2 = Path(td) / "two.jsonc"
        path2.write_text('{"providers": []}', encoding="utf-8", newline="")
        with pytest.raises(ConfigError):
            ConfigDocument.load(path2)
        path3 = Path(td) / "three.jsonc"
        path3.write_text('{"providers": {"openrouter": []}}', encoding="utf-8", newline="")
        with pytest.raises(ConfigError):
            ConfigDocument.load(path3)


def test_preserves_utf8_bom_crlf_and_tab_indentation() -> None:
    import tempfile

    body = (
        "{\r\n"
        '\t"$schema": "https://opencode.ai/config.json",\r\n'
        '\t"providers": {\r\n'
        '\t\t"openrouter": {\r\n'
        '\t\t\t"models": {\r\n'
        '\t\t\t\t"a/b": {\r\n'
        '\t\t\t\t\t"variants": []\r\n'
        "\t\t\t\t}\r\n"
        "\t\t\t}\r\n"
        "\t\t}\r\n"
        "\t}\r\n"
        "}\r\n"
    )
    raw = codecs.BOM_UTF8 + body.encode("utf-8")
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_bytes(raw)
        doc = ConfigDocument.load(path)
        assert doc.encoding == "utf-8-sig"
        assert doc.newline == "\r\n"
        assert doc.indent_unit == "\t"
        new_text = doc.build_model_variants_update("a/b", set(), _desired())
        new_doc = doc.with_text(new_text)
        encoded = new_doc.encode_text()
        assert encoded.startswith(codecs.BOM_UTF8)
        assert b"\r\n" in encoded
        assert b"\n" not in encoded.replace(b"\r\n", b"")
        assert '\t\t\t\t\t\t"id"' in new_text


def test_utf16_encoding_is_detected_and_preserved_roundtrip() -> None:
    import tempfile

    text = '{"providers": {"openrouter": {"models": {"a/b": {"variants": []}}}}}'
    raw = text.encode("utf-16")
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_bytes(raw)
        doc = ConfigDocument.load(path)
        assert doc.encoding == "utf-16"
        new_text = doc.build_model_variants_update("a/b", set(), _desired())
        new_doc = doc.with_text(new_text)
        encoded = new_doc.encode_text()
        assert encoded.startswith(codecs.BOM_UTF16_LE) or encoded.startswith(codecs.BOM_UTF16_BE)
        decoded = encoded.decode("utf-16")
        assert (
            json.loads(decoded)["providers"]["openrouter"]["models"]["a/b"]["variants"][0]["id"]
            == "Provider: Venice"
        )


def test_detect_codec_variants() -> None:
    assert detect_codec(b"\xef\xbb\xbf{}") == "utf-8-sig"
    assert detect_codec(b"\xff\xfe\x00\x00") == "utf-32"
    assert detect_codec(b"\xff\xfe{\x00") == "utf-16"
    assert detect_codec(b"{}") == "utf-8"


def test_new_file_document_inserts_nested_structure() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        doc = ConfigDocument.for_new_file(path)
        assert doc.exists is False
        new_text = doc.build_model_variants_update("a/b", set(), _desired())
        new_doc = doc.with_text(new_text)
        assert new_doc.data["$schema"] == "https://opencode.ai/config.json"
        assert (
            new_doc.data["providers"]["openrouter"]["models"]["a/b"]["variants"][0]["id"]
            == "Provider: Venice"
        )
        assert new_text.endswith("\n")


def test_openrouter_models_and_references() -> None:
    import tempfile as _tempfile

    text = """{
  "model": {"providerID": "openrouter", "model": "deepseek/root-model"},
  "small_model": "openrouter/deepseek/small-model#high",
  "agents": {
    "a": {"model": "openrouter/deepseek/agent-model"},
    "b": {"model": "anthropic/claude"},
  },
  "commands": {"c": {"model": "openrouter/deepseek/agent-model#low", "template": "x"}},
  "providers": {
    "openrouter": {
      "models": {
        "alias": {"modelID": "deepseek/real-model"},
        "deepseek/plain-model": {},
      }
    }
  },
  "provider": {
    "openrouter": {"models": {"deepseek/legacy-model": {"variants": {"Old": {}}}}}
  }
}"""
    with _tempfile.TemporaryDirectory() as td:
        path = Path(td) / "opencode.jsonc"
        path.write_text(text, encoding="utf-8", newline="")
        doc = ConfigDocument.load(path)
        mapping, warnings = openrouter_model_map(doc)
        assert mapping["alias"] == "deepseek/real-model"
        assert mapping["deepseek/plain-model"] == "deepseek/plain-model"
        assert mapping["deepseek/legacy-model"] == "deepseek/legacy-model"
        assert warnings and "Legacy" in warnings[0]
        refs = doc.openrouter_model_references()
        assert "deepseek/root-model" in refs
        assert "deepseek/small-model" in refs
        assert "deepseek/agent-model" in refs
        assert "anthropic/claude" not in refs
        assert doc.has_legacy_provider_variants() == ["deepseek/legacy-model"]
