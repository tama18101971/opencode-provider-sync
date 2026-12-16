"""OpenCode configuration document reading, validation and surgical editing.

Only the tool-owned variants inside
``providers.openrouter.models.<model>.variants`` are ever modified. All other
text (third-party providers, MCP servers, agents, plugins, models, API keys,
unknown fields, user variants, comments, formatting) is preserved.
"""

from __future__ import annotations

import codecs
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigConflictError, ConfigError, JsoncError
from .jsonc import (
    Edit,
    Node,
    apply_edits,
    detect_indent_unit,
    detect_newline,
    extract_comments,
    find_member,
    find_path,
    line_indent,
    node_to_python,
    parse,
    pretty_value,
    slices_outside_spans,
)

SCHEMA_URL = "https://opencode.ai/config.json"
PROVIDER_ID = "openrouter"


@dataclass
class VariantItemInfo:
    id: str | None
    data: Any
    raw: str
    start: int
    end: int


@dataclass
class ModelVariantsInfo:
    model_exists: bool
    variants_present: bool
    variants_is_array: bool
    items: list[VariantItemInfo] = field(default_factory=list)


def detect_codec(raw: bytes) -> str:
    """Detect BOM-based encoding; plain UTF-8 is the default."""
    if raw.startswith(codecs.BOM_UTF32_LE) or raw.startswith(codecs.BOM_UTF32_BE):
        return "utf-32"
    if raw.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        return "utf-16"
    return "utf-8"


def check_config_structure(data: Any) -> list[str]:
    """Validate the parts of the OpenCode configuration this tool understands.

    Unknown fields and unknown top-level keys are allowed and preserved.
    Returns a list of human-readable problems (empty means OK).
    """
    problems: list[str] = []
    if not isinstance(data, dict):
        return ["Configuration root must be a JSON object"]

    def check_provider_map(container_name: str, legacy: bool) -> None:
        container = data.get(container_name)
        if container is None:
            return
        if not isinstance(container, dict):
            problems.append(f"{container_name} must be an object")
            return
        for provider_id, provider_cfg in container.items():
            if not isinstance(provider_id, str):
                problems.append(f"{container_name} keys must be strings")
                continue
            # Only inspect the OpenRouter provider. Third-party provider configurations are
            # preserved verbatim and may use provider-specific fields we do not understand.
            if provider_id != PROVIDER_ID:
                continue
            if not isinstance(provider_cfg, dict):
                problems.append(f"{container_name}.{provider_id} must be an object")
                continue
            if provider_cfg.get("models") is None:
                continue
            models = provider_cfg.get("models")
            if not isinstance(models, dict):
                problems.append(f"{container_name}.{provider_id}.models must be an object")
                continue
            for model_id, model_cfg in models.items():
                prefix = f"{container_name}.{provider_id}.models.{model_id}"
                if not isinstance(model_cfg, dict):
                    problems.append(f"{prefix} must be an object")
                    continue
                if "variants" not in model_cfg:
                    continue
                variants = model_cfg["variants"]
                if legacy:
                    if not isinstance(variants, dict):
                        problems.append(f"{prefix}.variants (legacy) must be an object")
                    continue
                if not isinstance(variants, list):
                    problems.append(f"{prefix}.variants must be an array")
                    continue
                seen_ids: set[str] = set()
                for index, item in enumerate(variants):
                    item_prefix = f"{prefix}.variants[{index}]"
                    if not isinstance(item, dict):
                        problems.append(f"{item_prefix} must be an object")
                        continue
                    variant_id = item.get("id")
                    if not isinstance(variant_id, str) or not variant_id.strip():
                        problems.append(f"{item_prefix}.id must be a non-empty string")
                        continue
                    if variant_id in seen_ids:
                        problems.append(f"{item_prefix}.id duplicates variant id {variant_id!r}")
                    seen_ids.add(variant_id)
                    for field_name in ("settings", "headers", "body"):
                        if field_name in item and not isinstance(item[field_name], dict):
                            problems.append(f"{item_prefix}.{field_name} must be an object")

    check_provider_map("providers", legacy=False)
    check_provider_map("provider", legacy=True)

    if "model" in data:
        model_ref = data["model"]
        if not isinstance(model_ref, (str, dict)):
            problems.append("model must be a string or an object")
        elif isinstance(model_ref, dict):
            if not isinstance(model_ref.get("providerID"), str) or not isinstance(
                model_ref.get("model"), str
            ):
                problems.append("model object must contain string providerID and model")
    return problems


class ConfigDocument:
    """An OpenCode JSON/JSONC configuration document."""

    def __init__(
        self,
        path: Path,
        *,
        exists: bool,
        encoding: str,
        text: str,
        data: dict[str, Any],
        ast: Node | None,
        newline: str,
        indent_unit: str,
    ) -> None:
        self.path = path
        self.exists = exists
        self.encoding = encoding
        self.text = text
        self.data = data
        self.ast = ast
        self.newline = newline
        self.indent_unit = indent_unit

    @classmethod
    def load(cls, path: str | os.PathLike[str], *, strict: bool = True) -> ConfigDocument:
        p = Path(path)
        if not p.exists():
            return cls(
                p,
                exists=False,
                encoding="utf-8",
                text="",
                data={},
                ast=None,
                newline="\r\n" if os.name == "nt" else "\n",
                indent_unit="  ",
            )
        if not p.is_file():
            raise ConfigError(f"Configuration path is not a file: {p}")
        try:
            raw = p.read_bytes()
        except OSError as exc:
            raise ConfigError(f"Cannot read configuration {p}: {exc}") from None
        encoding = detect_codec(raw)
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError as exc:
            raise ConfigError(f"Cannot decode configuration {p} as UTF-8/UTF-16: {exc}") from None
        return cls.from_text(p, text, exists=True, encoding=encoding, strict=strict)

    @classmethod
    def from_text(
        cls,
        path: str | os.PathLike[str],
        text: str,
        *,
        exists: bool = True,
        encoding: str = "utf-8",
        strict: bool = True,
    ) -> ConfigDocument:
        try:
            ast = parse(text)
        except JsoncError as exc:
            raise ConfigError(f"Invalid JSONC in {path}: {exc}") from None
        if ast.kind != "object":
            raise ConfigError(f"Configuration root in {path} must be a JSON object")
        data = node_to_python(ast)
        if not isinstance(data, dict):  # pragma: no cover - parse guarantees this
            raise ConfigError("Configuration root must be a JSON object")
        problems = check_config_structure(data)
        if strict and problems:
            raise ConfigError("Invalid OpenCode configuration: " + "; ".join(problems))
        return cls(
            Path(path),
            exists=exists,
            encoding=encoding,
            text=text,
            data=data,
            ast=ast,
            newline=detect_newline(text),
            indent_unit=detect_indent_unit(text),
        )

    @classmethod
    def for_new_file(cls, path: str | os.PathLike[str]) -> ConfigDocument:
        """Create an in-memory schema-only document for a file that does not exist yet."""
        newline = "\r\n" if os.name == "nt" else "\n"
        text = pretty_value({"$schema": SCHEMA_URL}, "  ", newline, "") + newline
        doc = cls.from_text(path, text, exists=False, encoding="utf-8")
        return doc

    def encode_text(self, text: str | None = None) -> bytes:
        value = self.text if text is None else text
        return value.encode(self.encoding)

    def with_text(self, new_text: str, *, strict: bool = True) -> ConfigDocument:
        return ConfigDocument.from_text(
            self.path,
            new_text,
            exists=True,
            encoding=self.encoding,
            strict=strict,
        )

    # ------------------------------------------------------------------ queries
    def openrouter_models_v2(self) -> dict[str, dict[str, Any]]:
        providers = self.data.get("providers")
        if not isinstance(providers, dict):
            return {}
        provider = providers.get(PROVIDER_ID)
        if not isinstance(provider, dict):
            return {}
        models = provider.get("models")
        if not isinstance(models, dict):
            return {}
        return {k: v for k, v in models.items() if isinstance(v, dict)}

    def openrouter_models_legacy(self) -> dict[str, dict[str, Any]]:
        provider_cfg = self.data.get("provider")
        if not isinstance(provider_cfg, dict):
            return {}
        provider = provider_cfg.get(PROVIDER_ID)
        if not isinstance(provider, dict):
            return {}
        models = provider.get("models")
        if not isinstance(models, dict):
            return {}
        return {k: v for k, v in models.items() if isinstance(v, dict)}

    def has_legacy_provider_variants(self) -> list[str]:
        """Return legacy ``provider.openrouter.models`` entries that contain variants."""
        result: list[str] = []
        for model_id, model_cfg in self.openrouter_models_legacy().items():
            variants = model_cfg.get("variants")
            if isinstance(variants, dict) and variants:
                result.append(model_id)
        return result

    def openrouter_model_references(self) -> list[str]:
        """Return OpenRouter API model IDs referenced by model selectors in the config."""
        refs: list[str] = []

        def parse_selector(value: Any) -> None:
            if isinstance(value, str):
                prefix = PROVIDER_ID + "/"
                if value.startswith(prefix):
                    model_part = value[len(prefix) :]
                    if "#" in model_part:
                        model_part = model_part.split("#", 1)[0]
                    if model_part:
                        refs.append(model_part)
            elif isinstance(value, dict):
                if value.get("providerID") == PROVIDER_ID and isinstance(value.get("model"), str):
                    refs.append(value["model"])

        if "model" in self.data:
            parse_selector(self.data["model"])
        parse_selector(self.data.get("small_model"))
        for table_name in ("agents", "agent", "mode", "commands", "command"):
            table = self.data.get(table_name)
            if not isinstance(table, dict):
                continue
            for entry in table.values():
                if isinstance(entry, dict) and "model" in entry:
                    parse_selector(entry["model"])
        return refs

    def get_variant_info(self, model_key: str) -> ModelVariantsInfo:
        models = self.openrouter_models_v2()
        if model_key not in models:
            return ModelVariantsInfo(False, False, True, [])
        model_cfg = models[model_key]
        if "variants" not in model_cfg:
            return ModelVariantsInfo(True, False, True, [])
        variants = model_cfg["variants"]
        if not isinstance(variants, list):
            return ModelVariantsInfo(True, True, False, [])
        array_node = (
            find_path(self.ast, ["providers", PROVIDER_ID, "models", model_key, "variants"])
            if self.ast
            else None
        )
        items: list[VariantItemInfo] = []
        if array_node is None or array_node.kind != "array":
            return ModelVariantsInfo(True, True, False, [])
        for node in array_node.items:
            value = node_to_python(node)
            variant_id = (
                value.get("id")
                if isinstance(value, dict) and isinstance(value.get("id"), str)
                else None
            )
            items.append(
                VariantItemInfo(
                    id=variant_id,
                    data=value,
                    raw=self.text[node.start : node.end],
                    start=node.start,
                    end=node.end,
                )
            )
        return ModelVariantsInfo(True, True, True, items)

    # ------------------------------------------------------------------ editing
    def build_model_variants_update(
        self,
        model_key: str,
        remove_ids: set[str],
        desired: list[dict[str, Any]],
        *,
        keep_items: Sequence[VariantItemInfo] | None = None,
    ) -> str:
        """Return new document text with managed variants replaced for ``model_key``.

        ``keep_items`` are user variants (raw text is preserved). Existing items whose
        id is in ``remove_ids`` are removed. ``desired`` are tool-owned variant objects
        to append in order.
        """
        if self.ast is None:
            raise ConfigError("Cannot edit a configuration that does not exist")

        array_node = find_path(
            self.ast, ["providers", PROVIDER_ID, "models", model_key, "variants"]
        )
        if array_node is not None:
            if array_node.kind != "array":
                raise ConfigConflictError(
                    f"providers.openrouter.models.{model_key}.variants is not an array; refusing to overwrite"
                )
            info = self.get_variant_info(model_key)
            if keep_items is None:
                keep_items = [
                    item for item in info.items if item.id is None or item.id not in remove_ids
                ]
            new_array_text = self._render_replaced_array(array_node, keep_items, desired)
            new_text = apply_edits(
                self.text, [Edit(array_node.start, array_node.end, new_array_text)]
            )
            self._verify_new_text(new_text)
            return new_text

        # variants key does not exist: either the model entry exists without variants
        # or some containers are missing.
        current = self.ast
        parts = ["providers", PROVIDER_ID, "models"]
        for index, part in enumerate(parts):
            member = find_member(current, part)
            if member is None:
                remaining_parts = parts[index:]
                nested: Any = {model_key: {"variants": desired}}
                for key in reversed(remaining_parts[1:]):
                    nested = {key: nested}
                edit = self._insert_member_edit(current, part, nested)
                new_text = apply_edits(self.text, [edit])
                self._verify_new_text(new_text)
                return new_text
            if member.value.kind != "object":
                raise ConfigConflictError(
                    f"{'.'.join(parts[: index + 1])} is not an object; refusing to overwrite"
                )
            current = member.value

        model_member = find_member(current, model_key)
        if model_member is None:
            edit = self._insert_member_edit(current, model_key, {"variants": desired})
        else:
            if model_member.value.kind != "object":
                raise ConfigConflictError(
                    f"providers.openrouter.models.{model_key} is not an object; refusing to overwrite"
                )
            existing_variants = find_member(model_member.value, "variants")
            if existing_variants is not None:
                raise ConfigConflictError(
                    f"providers.openrouter.models.{model_key}.variants exists but is not an array"
                )
            edit = self._insert_member_edit(model_member.value, "variants", desired)
        new_text = apply_edits(self.text, [edit])
        self._verify_new_text(new_text)
        return new_text

    def _verify_new_text(self, new_text: str) -> None:
        try:
            ast = parse(new_text)
        except JsoncError as exc:
            raise ConfigError(
                f"Internal error: planned configuration edit is invalid JSONC: {exc}"
            ) from None
        if ast.kind != "object":
            raise ConfigError("Internal error: planned configuration root is not an object")
        problems = check_config_structure(node_to_python(ast))
        if problems:
            raise ConfigError(
                "Internal error: planned edit violates structure: " + "; ".join(problems)
            )

    def _render_replaced_array(
        self,
        array_node: Node,
        keep_items: Sequence[VariantItemInfo],
        desired: list[dict[str, Any]],
    ) -> str:
        text = self.text
        indent_unit = self.indent_unit
        newline = self.newline
        arr_line_indent = line_indent(text, array_node.start)
        if array_node.items and newline in text[array_node.start : array_node.items[0].start]:
            item_indent = line_indent(text, array_node.items[0].start)
        elif array_node.items and "\n" in text[array_node.start : array_node.items[0].start]:
            item_indent = line_indent(text, array_node.items[0].start)
        else:
            item_indent = arr_line_indent + indent_unit

        keep_spans = [(item.start, item.end) for item in keep_items]
        removed_segments = slices_outside_spans(
            text, array_node.start + 1, array_node.end - 1, keep_spans
        )
        comments: list[str] = []
        for segment in removed_segments:
            comments.extend(extract_comments(segment))

        last_has_comma = bool(array_node.items and array_node.items[-1].comma is not None)

        lines: list[str] = []
        for comment in comments:
            normalized = comment.replace("\r\n", "\n").replace("\r", "\n")
            if newline != "\n":
                normalized = normalized.replace("\n", newline)
            lines.append(item_indent + normalized)

        item_lines: list[str] = []
        for item in keep_items:
            raw = text[item.start : item.end]
            item_lines.append(item_indent + raw)
        for variant in desired:
            rendered = pretty_value(variant, indent_unit, newline, item_indent)
            item_lines.append(item_indent + rendered)

        for index, line in enumerate(item_lines):
            needs_comma = index < len(item_lines) - 1 or (
                index == len(item_lines) - 1 and last_has_comma
            )
            lines.append(line + ("," if needs_comma else ""))

        if not lines:
            return "[]"
        return "[" + newline + newline.join(lines) + newline + arr_line_indent + "]"

    def _insert_member_edit(self, obj: Node, key: str, value: Any) -> Edit:
        text = self.text
        indent_unit = self.indent_unit
        newline = self.newline
        if obj.kind != "object":
            raise ConfigConflictError("Cannot insert a key into a non-object value")
        multiline = "\n" in text[obj.start : obj.end]
        parent_indent = line_indent(text, obj.start)

        def member_text(member_indent: str) -> str:
            key_text = json.dumps(key, ensure_ascii=False)
            rendered = pretty_value(value, indent_unit, newline, member_indent)
            return f"{key_text}: {rendered}"

        if not obj.members:
            inner = text[obj.start + 1 : obj.end - 1]
            if not multiline and inner.strip() == "":
                return Edit(obj.end - 1, obj.end - 1, " " + member_text("") + " ")
            child_indent = parent_indent + indent_unit
            insertion = newline + child_indent + member_text(child_indent) + newline + parent_indent
            return Edit(obj.end - 1, obj.end - 1, insertion)

        last = obj.members[-1]
        if multiline:
            last_indent = line_indent(text, last.start)
            m_text = member_text(last_indent)
            if last.comma is not None:
                return Edit(last.comma.end, last.comma.end, newline + last_indent + m_text + ",")
            return Edit(last.end, last.end, "," + newline + last_indent + m_text)
        # Single-line object with members.
        m_text = member_text("")
        if last.comma is not None:
            return Edit(last.comma.end, last.comma.end, " " + m_text + ",")
        return Edit(last.end, last.end, ", " + m_text)


def openrouter_model_map(doc: ConfigDocument) -> tuple[dict[str, str], list[str]]:
    """Return mapping config model key -> OpenRouter API model id and warnings."""
    warnings: list[str] = []
    result: dict[str, str] = {}
    for model_key, model_cfg in doc.openrouter_models_v2().items():
        model_id = model_cfg.get("modelID")
        if isinstance(model_id, str) and model_id.strip():
            result[model_key] = model_id.strip()
        else:
            result[model_key] = model_key
    for model_key in doc.openrouter_models_legacy():
        if model_key not in result:
            result[model_key] = model_key
            warnings.append(
                f"Legacy provider.openrouter.models.{model_key} found (deprecated OpenCode v1 layout); "
                "its variants are left untouched"
            )
    return result, warnings
