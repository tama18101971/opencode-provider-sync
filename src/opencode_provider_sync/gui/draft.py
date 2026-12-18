"""Format-preserving TOML draft shared by the visual form and text editor (S14).

The module has no Qt dependency and never writes files. Semantic validation is
delegated exclusively to :func:`settings.parse_settings_bytes`; point edits are
performed through TOMLKit nodes and containers so comments, ordering, table
style and unknown data survive symbol-level changes. TOMLKit is optional for the
CLI profile, but there is deliberately no fallback parser: without it a draft is
kept as text with an explicit diagnostic and cannot be patched.
"""

from __future__ import annotations

import codecs
import copy
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib

from ..errors import SettingsError
from ..services import Issue
from ..settings import (
    Settings,
    UnknownSettingError,
    format_toml_path,
    parse_settings_bytes,
)
from ..transaction import FileSnapshot, TransactionError, take_snapshot

_TOMLKIT: Any = None
_TOMLKIT_CONTAINER: Any = None
_TOMLKIT_ARRAY: Any = None
_TOMLKIT_COMMENT: Any = None
_TOMLKIT_INLINE_TABLE: Any = None
_TOMLKIT_NULL: Any = None
_TOMLKIT_STRING: Any = None
_TOMLKIT_TABLE: Any = None
_TOMLKIT_WHITESPACE: Any = None
_TOMLKIT_AOT: Any = None

try:
    import tomlkit as _imported_tomlkit
    from tomlkit.container import Container as _ImportedContainer  # type: ignore[import-not-found, unused-ignore]
    from tomlkit.items import Array as _ImportedArray  # type: ignore[import-not-found, unused-ignore]
    from tomlkit.items import Comment as _ImportedComment
    from tomlkit.items import InlineTable as _ImportedInlineTable
    from tomlkit.items import Null as _ImportedNull
    from tomlkit.items import String as _ImportedString
    from tomlkit.items import Table as _ImportedTable
    from tomlkit.items import Whitespace as _ImportedWhitespace
except ImportError:  # pragma: no cover - GUI extra may be absent in CLI env
    pass
else:
    _TOMLKIT = _imported_tomlkit
    _TOMLKIT_CONTAINER = _ImportedContainer
    _TOMLKIT_ARRAY = _ImportedArray
    _TOMLKIT_COMMENT = _ImportedComment
    _TOMLKIT_INLINE_TABLE = _ImportedInlineTable
    _TOMLKIT_NULL = _ImportedNull
    _TOMLKIT_STRING = _ImportedString
    _TOMLKIT_TABLE = _ImportedTable
    _TOMLKIT_WHITESPACE = _ImportedWhitespace
    try:
        from tomlkit.items import AoT as _ImportedAoT
    except ImportError:  # pragma: no cover - older TOMLKit without AoT export
        pass
    else:
        _TOMLKIT_AOT = _ImportedAoT

_SYNTAX_POSITION_RE = re.compile(r"\(at line (\d+), column (\d+)\)")


@dataclass
class SettingsDraft:
    """The single shared TOML buffer used by the form and the text editor."""

    path: Path
    original_snapshot: FileSnapshot
    bom: bool
    newline: str
    original_text: str
    text: str
    document: Any | None = None
    settings: Settings | None = None
    issues: tuple[Issue, ...] = ()
    dirty: bool = False
    revision: int = 0
    mixed_newlines: bool = False
    _line_endings: tuple[str, ...] = field(default=(), repr=False, compare=False)
    _validated_text: str | None = field(default=None, repr=False, compare=False)


def _detect_newlines(decoded: str) -> tuple[str, bool, tuple[str, ...]]:
    endings = re.findall(r"\r\n|\r|\n", decoded)
    if not endings:
        return "\n", False, ()
    unique = set(endings)
    if len(unique) == 1:
        return endings[0], False, tuple(endings)
    return endings[0], True, tuple(endings)


def _render_newlines(draft: SettingsDraft, text: str) -> str:
    if "\n" not in text:
        return text
    if not draft.mixed_newlines:
        return text.replace("\n", draft.newline)
    parts = text.split("\n")
    rendered: list[str] = []
    for index, part in enumerate(parts[:-1]):
        ending = draft._line_endings[index] if index < len(draft._line_endings) else draft.newline
        rendered.append(part + ending)
    rendered.append(parts[-1])
    return "".join(rendered)


def _draft_bytes(draft: SettingsDraft, text: str | None = None) -> bytes:
    source = draft.text if text is None else text
    rendered = _render_newlines(draft, source).encode("utf-8")
    return codecs.BOM_UTF8 + rendered if draft.bom else rendered


def _syntax_position(message: str, text: str) -> tuple[int | None, int | None]:
    match = _SYNTAX_POSITION_RE.search(message)
    if match is not None:
        return int(match.group(1)), int(match.group(2))
    if "at end of document" in message:
        lines = text.split("\n")
        return len(lines), len(lines[-1]) + 1
    return None, None


def _parse_plain_data(raw_text: str) -> dict[str, Any] | None:
    try:
        value = tomllib.loads(raw_text)
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def _document_values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _document_values_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _document_values_equal(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    if type(left) is not type(right):
        return False
    if isinstance(left, float) and math.isnan(left) and math.isnan(right):
        return True
    return bool(left == right)


def _document_for_text(raw_text: str, serialized_text: str) -> tuple[Any | None, Issue | None]:
    if _TOMLKIT is None:
        return None, Issue(
            code="tomlkit_unavailable",
            severity="error",
            message="TOMLKit is required to parse and edit the settings draft",
            field="settings",
        )
    standard_data = _parse_plain_data(serialized_text)
    if standard_data is None:
        return None, Issue(
            code="toml_parser_mismatch",
            severity="error",
            message="The standard TOML parser did not produce a settings mapping",
            field="settings",
        )
    try:
        parsed = _TOMLKIT.parse(raw_text)
        parsed_data = parsed.unwrap()
    except Exception as exc:  # pragma: no cover - depends on the optional TOMLKit
        return None, Issue(
            code="toml_parser_mismatch",
            severity="error",
            message=f"TOMLKit could not parse the settings document: {exc}",
            field="settings",
        )
    if not _document_values_equal(parsed_data, standard_data):
        return None, Issue(
            code="toml_parser_mismatch",
            severity="error",
            message="TOMLKit and the standard parser disagree on the settings document",
            field="settings",
        )
    return parsed, None


def validate_draft(draft: SettingsDraft) -> tuple[Issue, ...]:
    """Validate the complete current buffer through the single shared core validator."""

    try:
        raw = _draft_bytes(draft)
        serialized_text = raw.decode("utf-8-sig")
    except UnicodeEncodeError:
        issue = Issue(
            code="settings_invalid",
            severity="error",
            message="Settings text is not valid UTF-8",
            field="settings",
        )
        draft.settings = None
        draft.document = None
        draft.issues = (issue,)
        draft._validated_text = None
        return draft.issues
    try:
        settings = parse_settings_bytes(raw, base_dir=draft.path.parent, source=draft.path)
    except UnknownSettingError as exc:
        issues = tuple(
            Issue(
                code=exc.code,
                severity="error",
                message=str(exc),
                field=format_toml_path(path),
            )
            for path in exc.paths
        )
        draft.settings = None
        draft.document = None
        draft.issues = issues
        draft._validated_text = None
        return issues
    except SettingsError as exc:
        message = str(exc)
        if message.startswith("Invalid TOML in "):
            line, column = _syntax_position(message, draft.text)
            issue = Issue(
                code="toml_syntax",
                severity="error",
                message=message,
                line=line,
                column=column,
            )
        else:
            issue = Issue(
                code="settings_invalid",
                severity="error",
                message=message,
                field="settings",
            )
        draft.settings = None
        draft.document = None
        draft.issues = (issue,)
        draft._validated_text = None
        return draft.issues

    document, mismatch = _document_for_text(draft.text, serialized_text)
    if mismatch is not None:
        draft.settings = None
        draft.document = None
        draft.issues = (mismatch,)
        draft._validated_text = None
        return draft.issues
    draft.document = document
    draft.settings = settings
    draft.issues = ()
    draft._validated_text = draft.text
    return ()


def open_draft(path: Path) -> SettingsDraft:
    """Read a TOML file into a single draft without writing anything to disk."""

    target = Path(path)
    try:
        snapshot = take_snapshot(target)
    except TransactionError as exc:
        raise SettingsError(str(exc)) from None
    if snapshot.exists:
        if not target.is_file():
            raise SettingsError(f"Settings path is not a file: {target}")
        try:
            decoded = snapshot.data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise SettingsError(f"Settings file is not valid UTF-8: {target}") from None
        bom = snapshot.data.startswith(codecs.BOM_UTF8)
        newline, mixed, endings = _detect_newlines(decoded)
        text = decoded.replace("\r\n", "\n").replace("\r", "\n")
    else:
        bom = False
        newline = "\n"
        mixed = False
        endings = ()
        text = ""
    draft = SettingsDraft(
        path=target,
        original_snapshot=snapshot,
        bom=bom,
        newline=newline,
        original_text=text,
        text=text,
        dirty=False,
        revision=0,
        mixed_newlines=mixed,
        _line_endings=endings,
    )
    validate_draft(draft)
    return draft


def edit_text(draft: SettingsDraft, text: str) -> None:
    """Replace the current text buffer, preserving even syntactically broken input."""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized == draft.text:
        return
    draft.text = normalized
    draft.revision += 1
    draft.dirty = normalized != draft.original_text
    draft.document = None
    draft.settings = None
    draft.issues = ()
    draft._validated_text = None


def _is_trivia_node(node: Any) -> bool:
    if node is None:
        return True
    if _TOMLKIT_COMMENT is not None and isinstance(node, _TOMLKIT_COMMENT):
        return True
    if _TOMLKIT_WHITESPACE is not None and isinstance(node, _TOMLKIT_WHITESPACE):
        return True
    return False


def _is_table_node(node: Any) -> bool:
    if node is None or _is_trivia_node(node):
        return False
    if _TOMLKIT_ARRAY is not None and isinstance(node, _TOMLKIT_ARRAY):
        return False
    if isinstance(node, (str, bytes, list, tuple, int, float, bool)):
        return False
    return (
        callable(getattr(node, "__getitem__", None))
        and callable(getattr(node, "__setitem__", None))
        and callable(getattr(node, "__contains__", None))
    )


def _is_inline_table_node(node: Any) -> bool:
    return _TOMLKIT_INLINE_TABLE is not None and isinstance(node, _TOMLKIT_INLINE_TABLE)


def _is_null_node(node: Any) -> bool:
    return _TOMLKIT_NULL is not None and isinstance(node, _TOMLKIT_NULL)


def _is_whitespace_node(node: Any) -> bool:
    return _TOMLKIT_WHITESPACE is not None and isinstance(node, _TOMLKIT_WHITESPACE)


def _whitespace_s(node: Any) -> str | None:
    if not _is_whitespace_node(node):
        return None
    return str(node.s)


def _set_whitespace_s(node: Any, text: str) -> None:
    node._s = text


def _inline_key_indices(body: list[Any]) -> list[int]:
    indices: list[int] = []
    for index, entry in enumerate(body):
        if not isinstance(entry, (tuple, list)) or len(entry) < 2:
            continue
        entry_key, entry_value = entry
        if entry_key is not None and not _is_null_node(entry_value):
            indices.append(index)
    return indices


def _inline_separator_style(body: list[Any], key_indices: list[int], trailing: list[Any]) -> str:
    last_key_index = key_indices[-1]
    previous_key_index = key_indices[-2] if len(key_indices) >= 2 else -1
    for index in range(last_key_index - 1, previous_key_index, -1):
        entry_key, entry_value = body[index]
        entry_text = _whitespace_s(entry_value)
        if entry_key is not None or entry_text is None or "," not in entry_text:
            continue
        following: list[str] = []
        for next_index in range(index + 1, last_key_index):
            next_key, next_value = body[next_index]
            next_text = _whitespace_s(next_value)
            if (
                next_key is None
                and next_text is not None
                and "," not in next_text
                and "\n" not in next_text
            ):
                following.append(next_text)
            else:
                break
        comma = entry_text
        if not comma.startswith(","):
            comma = "," + comma.replace(",", "", 1)
        return comma + "".join(following)
    closing: list[str] = []
    for entry_key, entry_value in trailing:
        entry_text = _whitespace_s(entry_value)
        if entry_key is not None or entry_text is None or "," in entry_text:
            continue
        if "\n" in entry_text or any(char not in " \t" for char in entry_text):
            return ","
        closing.append(entry_text)
    return "," + "".join(closing)


def _set_inline_table_value(table: Any, key: str, item: Any) -> bool:
    container = getattr(table, "_value", None)
    body = getattr(container, "_body", None)
    if container is None or not isinstance(body, list):
        return False
    body_before = list(body)
    key_indices = _inline_key_indices(body_before)

    table[key] = item

    appended_index: int | None = None
    for index in range(len(body) - 1, -1, -1):
        entry = body[index]
        if not isinstance(entry, (tuple, list)) or len(entry) < 2:
            continue
        entry_key, entry_value = entry
        if entry_key is not None and entry_value is item:
            appended_index = index
            break
    if appended_index is None:
        return True
    appended = body.pop(appended_index)
    entry_key = appended[0]

    trivia = getattr(item, "trivia", None)
    if trivia is not None:
        trivia.indent = ""
        trivia.comment = ""
        trivia.comment_ws = ""
        trivia.trail = ""

    if not key_indices:
        leading = [
            entry
            for entry in body_before
            if isinstance(entry, (tuple, list))
            and len(entry) >= 2
            and entry[0] is None
            and _is_whitespace_node(entry[1])
            and "," not in entry[1].s
            and "\n" not in entry[1].s
        ]
        if leading:
            trailing = [(None, _TOMLKIT_WHITESPACE(entry[1].s)) for entry in leading]
            body[:] = leading + [appended] + trailing
            map_index = len(leading)
        else:
            body[:] = [appended]
            map_index = 0
    else:
        last_key_index = key_indices[-1]
        prefix = body_before[: last_key_index + 1]
        trailing = body_before[last_key_index + 1 :]
        separator = _inline_separator_style(body_before, key_indices, trailing)
        separator_entry = (None, _TOMLKIT_WHITESPACE(separator))
        body[:] = prefix + [separator_entry, appended] + trailing
        map_index = len(prefix) + 1

    mapping = getattr(container, "_map", None)
    if isinstance(mapping, dict):
        mapping[entry_key] = map_index
    validation_cache = getattr(container, "_validation_cache", None)
    if validation_cache is not None:
        validation_cache.clear()
    return True


def _clear_inline_whitespace(body: list[Any], start: int, stop: int) -> None:
    for index in range(start, stop):
        entry = body[index]
        if not isinstance(entry, (tuple, list)) or len(entry) < 2:
            continue
        entry_key, entry_value = entry
        if entry_key is None and _is_whitespace_node(entry_value):
            entry_value._s = ""


def _delete_inline_table_value(table: Any, key: str, old_item: Any) -> bool:
    container = getattr(table, "_value", None)
    body = getattr(container, "_body", None)
    if container is None or not isinstance(body, list):
        return False
    target: int | None = None
    for index, entry in enumerate(body):
        if not isinstance(entry, (tuple, list)) or len(entry) < 2:
            continue
        entry_key, entry_value = entry
        if (
            entry_key is not None
            and getattr(entry_key, "key", None) == key
            and entry_value is old_item
        ):
            target = index
            break
    del table[key]
    if target is None:
        return True

    before_key = any(
        isinstance(entry, (tuple, list)) and len(entry) >= 2 and entry[0] is not None
        for entry in body[:target]
    )
    after_key = any(
        isinstance(entry, (tuple, list)) and len(entry) >= 2 and entry[0] is not None
        for entry in body[target + 1 :]
    )
    if not before_key and not after_key:
        _clear_inline_whitespace(body, 0, len(body))
        return True
    if not before_key:
        next_key = next(
            index for index in range(target + 1, len(body)) if body[index][0] is not None
        )
        _clear_inline_whitespace(body, target + 1, next_key)
        return True
    if not after_key:
        previous_key = next(
            index for index in range(target - 1, -1, -1) if body[index][0] is not None
        )
        _clear_inline_whitespace(body, previous_key + 1, target)
        return True
    next_key = next(index for index in range(target + 1, len(body)) if body[index][0] is not None)
    _clear_inline_whitespace(body, target + 1, next_key)
    return True


def _is_dotted_table(node: Any) -> bool:
    if _TOMLKIT_TABLE is None or not isinstance(node, _TOMLKIT_TABLE):
        return False
    dotted = getattr(node, "is_dotted", None)
    if callable(dotted):
        try:
            if bool(dotted()):
                return True
        except Exception:
            pass
    elif isinstance(dotted, bool) and dotted:
        return True
    return bool(getattr(node, "_is_dotted", False))


def _unwrap_item(item: Any) -> Any:
    unwrap = getattr(item, "unwrap", None)
    if callable(unwrap):
        try:
            return unwrap()
        except Exception:
            pass
    if isinstance(item, dict):
        return {key: _unwrap_item(value) for key, value in item.items()}
    if isinstance(item, list):
        return [_unwrap_item(value) for value in item]
    return item


def _render_item(item: Any) -> str:
    render = getattr(item, "_render", None)
    if callable(render):
        try:
            rendered = render()
        except Exception:
            rendered = None
        if isinstance(rendered, str):
            return rendered
    as_string = getattr(item, "as_string", None)
    if callable(as_string):
        try:
            rendered = as_string()
        except Exception:
            rendered = None
        if isinstance(rendered, str):
            return rendered
    return ""


def _string_style(item: Any) -> tuple[bool, bool]:
    rendered = _render_item(item).lstrip()
    if rendered.startswith("'''"):
        return True, True
    if rendered.startswith('"""'):
        return False, True
    if rendered.startswith("'"):
        return True, False
    if rendered.startswith('"'):
        return False, False
    literal = bool(getattr(item, "_literal", False))
    multiline = bool(getattr(item, "_multiline", False))
    return literal, multiline


def _literal_string_is_safe(value: str, multiline: bool) -> bool:
    if multiline:
        if "'''" in value or value.endswith("'"):
            return False
    elif "'" in value or "\n" in value:
        return False
    for char in value:
        code = ord(char)
        if char == "\t" or (multiline and char == "\n"):
            continue
        if code < 0x20 or code == 0x7F:
            return False
    return True


def _make_string_item(value: str, like_item: Any = None) -> Any:
    literal = False
    multiline = False
    if like_item is not None:
        literal, multiline = _string_style(like_item)
    if literal and _literal_string_is_safe(value, multiline):
        return _TOMLKIT.string(value, literal=True, multiline=multiline)
    if multiline:
        return _TOMLKIT.string(value, multiline=True)
    return _TOMLKIT.string(value)


def _make_item(value: Any, like_item: Any = None) -> Any:
    if isinstance(value, str):
        return _make_string_item(value, like_item)
    return _TOMLKIT.item(value)


def _copy_trivia(source: Any, target: Any, *, strip_comment: bool = False) -> None:
    source_trivia = getattr(source, "trivia", None)
    if source_trivia is None:
        return
    try:
        trivia = copy.copy(source_trivia)
    except Exception:
        trivia = source_trivia
    if strip_comment:
        for attribute in ("comment", "comment_ws"):
            if hasattr(trivia, attribute):
                try:
                    setattr(trivia, attribute, "")
                except Exception:
                    pass
    try:
        target.trivia = trivia
        return
    except Exception:
        pass
    target_trivia = getattr(target, "trivia", None)
    if target_trivia is None:
        return
    for attribute in ("indent", "comment_ws", "comment", "trail", "end"):
        if not hasattr(source_trivia, attribute) or not hasattr(target_trivia, attribute):
            continue
        value = getattr(source_trivia, attribute)
        if strip_comment and attribute in {"comment", "comment_ws"}:
            value = ""
        try:
            setattr(target_trivia, attribute, value)
        except Exception:
            pass


def _is_price_path(path: tuple[str, ...]) -> bool:
    return bool(path) and path[-1] in {
        "max_input_price_per_million",
        "max_output_price_per_million",
    }


def _values_equal(old: Any, new: Any, path: tuple[str, ...]) -> bool:
    if isinstance(old, bool) or isinstance(new, bool):
        return bool(type(old) is type(new) and old == new)
    if (
        _is_price_path(path)
        and isinstance(old, (str, int, float))
        and isinstance(new, (str, int, float))
    ):
        try:
            return Decimal(str(old)) == Decimal(str(new))
        except InvalidOperation:
            return False
    if isinstance(old, float) and isinstance(new, float):
        if math.isnan(old) and math.isnan(new):
            return True
    if isinstance(old, (int, float)) and isinstance(new, (int, float)):
        return bool(old == new)
    if isinstance(old, str) and isinstance(new, str):
        return bool(old == new)
    if isinstance(old, list) and isinstance(new, list):
        return len(old) == len(new) and all(
            _values_equal(old_item, new_item, ())
            for old_item, new_item in zip(old, new, strict=True)
        )
    return bool(type(old) is type(new) and old == new)


def _lookup_with_parent(
    document: Any, path: tuple[str, ...]
) -> tuple[bool, Any | None, Any | None]:
    current = document
    parent: Any | None = None
    for segment in path:
        if not _is_table_node(current):
            return False, None, None
        try:
            exists = segment in current
        except TypeError:
            return False, None, None
        if not exists:
            return False, parent, None
        parent = current
        current = current[segment]
    return True, parent, current


def _can_mutate_in_place(old_item: Any, value: Any) -> bool:
    old_value = _unwrap_item(old_item)
    if type(old_value) is not type(value):
        return False
    if (
        isinstance(value, str)
        and _TOMLKIT_STRING is not None
        and isinstance(old_item, _TOMLKIT_STRING)
    ):
        literal, multiline = _string_style(old_item)
        return not literal or _literal_string_is_safe(value, multiline)
    return True


def _mutate_item_in_place(old_item: Any, value: Any) -> bool:
    if not _can_mutate_in_place(old_item, value):
        return False
    try:
        old_item.value = value
    except (AttributeError, TypeError, ValueError):
        return False
    new_value = _unwrap_item(old_item)
    if isinstance(new_value, float) and isinstance(value, float):
        if math.isnan(new_value) and math.isnan(value):
            return True
    return bool(new_value == value)


def _set_mapping_value(parent: Any, key: str, old_item: Any, value: Any) -> None:
    if old_item is not None and _mutate_item_in_place(old_item, value):
        return
    replacement = _make_item(value, old_item if isinstance(value, str) else None)
    if old_item is not None:
        _copy_trivia(old_item, replacement)
    parent[key] = replacement


def _array_items(array: Any, expected_count: int) -> list[Any] | None:
    try:
        raw_items = list(array)
    except TypeError:
        raw_items = []
    if len(raw_items) == expected_count:
        return raw_items
    filtered = [item for item in raw_items if not _is_trivia_node(item)]
    if len(filtered) == expected_count:
        return filtered
    try:
        indexed = [array[index] for index in range(expected_count)]
    except Exception:
        return None
    if all(not _is_trivia_node(item) for item in indexed):
        return indexed
    return None


def _array_delete(array: Any, index: int) -> None:
    try:
        del array[index]
    except (AttributeError, TypeError):
        array.pop(index)


def _apply_insert_trivia(
    item: Any,
    reference: Any | None,
    *,
    after_reference: bool,
    force_space: bool,
) -> None:
    if reference is not None:
        _copy_trivia(reference, item, strip_comment=True)
        if after_reference:
            trivia = getattr(item, "trivia", None)
            if trivia is not None and hasattr(trivia, "indent"):
                indent = getattr(trivia, "indent", "")
                if isinstance(indent, str) and "\n" in indent:
                    try:
                        trivia.indent = indent.rsplit("\n", 1)[-1]
                    except Exception:
                        pass
    if force_space:
        trivia = getattr(item, "trivia", None)
        if trivia is not None and hasattr(trivia, "indent"):
            indent = getattr(trivia, "indent", "")
            if isinstance(indent, str) and not indent:
                try:
                    trivia.indent = " "
                except Exception:
                    pass


def _set_array_element(array: Any, index: int, old_item: Any, value: Any) -> None:
    if _mutate_item_in_place(old_item, value):
        return
    replacement = _make_item(value, old_item if isinstance(value, str) else None)
    _copy_trivia(old_item, replacement)
    array[index] = replacement


def _lcs_pairs(old_values: list[Any], new_values: list[Any]) -> list[tuple[int, int]]:
    old_length = len(old_values)
    new_length = len(new_values)
    lengths = [[0] * (new_length + 1) for _ in range(old_length + 1)]
    for old_index in range(old_length - 1, -1, -1):
        for new_index in range(new_length - 1, -1, -1):
            if old_values[old_index] == new_values[new_index]:
                lengths[old_index][new_index] = lengths[old_index + 1][new_index + 1] + 1
            else:
                lengths[old_index][new_index] = max(
                    lengths[old_index + 1][new_index],
                    lengths[old_index][new_index + 1],
                )
    pairs: list[tuple[int, int]] = []
    old_index = 0
    new_index = 0
    while old_index < old_length and new_index < new_length:
        if old_values[old_index] == new_values[new_index]:
            pairs.append((old_index, new_index))
            old_index += 1
            new_index += 1
        elif lengths[old_index + 1][new_index] >= lengths[old_index][new_index + 1]:
            old_index += 1
        else:
            new_index += 1
    return pairs


def _canonicalize_delayed_array_commas(array: Any) -> None:
    groups = getattr(array, "_value", None)
    if not isinstance(groups, list) or _TOMLKIT_WHITESPACE is None:
        return
    changed = False
    index = 0
    while index < len(groups):
        group = groups[index]
        indent = getattr(group, "indent", None)
        value = getattr(group, "value", None)
        comma = getattr(group, "comma", None)
        comment = getattr(group, "comment", None)
        indent_text = _whitespace_s(indent)
        if (
            (value is None or _is_null_node(value))
            and comma is None
            and comment is None
            and indent_text is not None
            and "," in indent_text
        ):
            previous_value_group = None
            for previous_index in range(index - 1, -1, -1):
                candidate = getattr(groups[previous_index], "value", None)
                if candidate is not None and not _is_null_node(candidate):
                    previous_value_group = groups[previous_index]
                    break
            cleaned = indent_text.replace(",", "", 1)
            if (
                previous_value_group is not None
                and getattr(previous_value_group, "comma", None) is None
            ):
                previous_value_group.comma = _TOMLKIT_WHITESPACE(",")
            next_group = groups[index + 1] if index + 1 < len(groups) else None
            if cleaned and next_group is not None:
                next_indent = getattr(next_group, "indent", None)
                next_indent_text = _whitespace_s(next_indent)
                next_value = getattr(next_group, "value", None)
                next_comment = getattr(next_group, "comment", None)
                is_trailing_closing = (
                    index + 1 == len(groups) - 1
                    and (next_value is None or _is_null_node(next_value))
                    and next_comment is None
                )
                next_has_newline = next_indent_text is not None and "\n" in next_indent_text
                if "\n" in cleaned and not next_has_newline:
                    if next_indent_text is not None:
                        _set_whitespace_s(next_indent, cleaned + next_indent_text)
                    else:
                        next_group.indent = _TOMLKIT_WHITESPACE(cleaned)
                elif not is_trailing_closing and "\n" not in cleaned:
                    if next_indent_text is not None:
                        _set_whitespace_s(next_indent, cleaned + next_indent_text)
                    elif next_indent is None:
                        next_group.indent = _TOMLKIT_WHITESPACE(cleaned)
            del groups[index]
            changed = True
            continue
        index += 1
    if changed:
        reindex = getattr(array, "_reindex", None)
        if callable(reindex):
            reindex()


def _edit_array(array: Any, new_values: list[str], path: tuple[str, ...]) -> bool:
    old_values = _unwrap_item(array)
    if not isinstance(old_values, list):
        return False
    if _values_equal(old_values, new_values, path):
        return False
    _canonicalize_delayed_array_commas(array)
    old_items = _array_items(array, len(old_values))
    if old_items is None:
        return False
    matches = _lcs_pairs(old_values, new_values)
    gaps: list[tuple[int, int, int, int]] = []
    previous_old = 0
    previous_new = 0
    for old_index, new_index in matches + [(len(old_values), len(new_values))]:
        gaps.append((previous_old, old_index, previous_new, new_index))
        previous_old = old_index + 1
        previous_new = new_index + 1

    was_empty = not old_values
    multiline = "\n" in _render_item(array)
    for old_start, old_end, new_start, new_end in reversed(gaps):
        old_count = old_end - old_start
        new_count = new_end - new_start
        paired = min(old_count, new_count)
        for offset in range(paired):
            _set_array_element(
                array,
                old_start + offset,
                old_items[old_start + offset],
                new_values[new_start + offset],
            )
        for index in range(old_end - 1, old_start + paired - 1, -1):
            _array_delete(array, index)
        for offset in range(paired, new_count):
            insert_index = old_start + offset
            if offset == 0:
                if paired > 0 and old_start + paired - 1 < len(array):
                    reference = array[old_start + paired - 1]
                    after_reference = True
                elif insert_index < len(array):
                    reference = array[insert_index]
                    after_reference = False
                elif insert_index > 0 and insert_index - 1 < len(array):
                    reference = array[insert_index - 1]
                    after_reference = True
                else:
                    reference = None
                    after_reference = False
            else:
                reference = array[insert_index - 1] if insert_index > 0 else None
                after_reference = True
            replacement = _make_item(new_values[new_start + offset])
            _apply_insert_trivia(
                replacement,
                reference,
                after_reference=after_reference,
                force_space=was_empty and not multiline and insert_index > 0,
            )
            if insert_index >= len(array):
                array.append(replacement)
            else:
                array.insert(insert_index, replacement)
    return True


def _new_table(*, is_super: bool, is_dotted: bool = False) -> Any:
    if not is_super:
        table = _TOMLKIT.table()
        if is_dotted:
            try:
                table = _TOMLKIT_TABLE(_TOMLKIT_CONTAINER(), is_dotted=True)
            except TypeError:  # pragma: no cover - compatibility with older TOMLKit
                try:
                    table._is_dotted = True
                except Exception:
                    pass
        return table
    try:
        return _TOMLKIT_TABLE(_TOMLKIT_CONTAINER(), is_super=True)
    except TypeError:  # pragma: no cover - compatibility with older TOMLKit
        table = _TOMLKIT.table()
        try:
            table._is_super = True
        except Exception:
            pass
        return table


def _body_entry_item(entry: Any) -> Any | None:
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        return entry[1]
    return None


def _body_item_is_table_section(entry: Any) -> bool:
    item = _body_entry_item(entry)
    if item is None:
        return False
    if _TOMLKIT_AOT is not None and isinstance(item, _TOMLKIT_AOT):
        return True
    if _TOMLKIT_TABLE is None or not isinstance(item, _TOMLKIT_TABLE):
        return False
    if _is_dotted_table(item):
        return False
    return True


def _move_root_key_before_tables(document: Any, key: str, stored_item: Any) -> None:
    body = getattr(document, "_body", None)
    if not isinstance(body, list):
        return
    entry_index: int | None = None
    for index in range(len(body) - 1, -1, -1):
        entry = body[index]
        if not isinstance(entry, (tuple, list)) or len(entry) < 2:
            continue
        if entry[1] is stored_item:
            entry_index = index
            break
        key_object = entry[0]
        if getattr(key_object, "key", None) == key:
            entry_index = index
            break
    if entry_index is None:
        return
    first_table: int | None = None
    for index, entry in enumerate(body):
        if _body_item_is_table_section(entry):
            first_table = index
            break
    if first_table is None or entry_index <= first_table:
        return
    moved = body.pop(entry_index)
    body.insert(first_table, moved)


def _insert_root_key(document: Any, key: str, value: Any) -> None:
    document[key] = _make_item(value)
    _move_root_key_before_tables(document, key, document[key])


def _insert_value(document: Any, path: tuple[str, ...], value: Any) -> bool:
    current = document
    consumed = 0
    while consumed < len(path):
        segment = path[consumed]
        if not _is_table_node(current) or segment not in current:
            break
        child = current[segment]
        if not _is_table_node(child):
            return False
        current = child
        consumed += 1
    if consumed >= len(path):
        return False
    remaining = path[consumed:]
    if _is_inline_table_node(current):
        node = current
        for segment in remaining[:-1]:
            child = _TOMLKIT.inline_table()
            if not _set_inline_table_value(node, segment, child):
                return False
            node = child
        return _set_inline_table_value(node, remaining[-1], _make_item(value))
    if len(remaining) == 1:
        if current is document:
            _insert_root_key(document, remaining[0], value)
        else:
            current[remaining[0]] = _make_item(value)
        return True
    node = current
    intermediates = remaining[:-1]
    if _is_dotted_table(current):
        for segment in intermediates:
            child = _new_table(is_super=False, is_dotted=True)
            node[segment] = child
            node = child
        node[remaining[-1]] = _make_item(value)
        return True
    for index, segment in enumerate(intermediates):
        is_last_intermediate = index == len(intermediates) - 1
        child = _new_table(is_super=not is_last_intermediate)
        node[segment] = child
        node = child
    node[remaining[-1]] = _make_item(value)
    return True


def _serialize_document(document: Any) -> str:
    as_string = getattr(document, "as_string", None)
    if callable(as_string):
        result = as_string()
    else:
        result = _TOMLKIT.dumps(document)
    return result if isinstance(result, str) else str(result)


def _preserve_final_newline(original: str, updated: str) -> str:
    if not original:
        if updated and not updated.endswith("\n"):
            return updated + "\n"
        return updated
    if original.endswith("\n"):
        if updated and not updated.endswith("\n"):
            return updated + "\n"
        return updated
    if updated.endswith("\n"):
        return updated[:-1]
    return updated


def edit_value(
    draft: SettingsDraft,
    path: tuple[str, ...],
    value: str | int | float | bool | list[str] | None,
) -> None:
    """Apply one tuple-path point edit; ``None`` deletes the local key.

    An invalid or unvalidated buffer is never patched by the form. A value edit
    on a validated draft mutates the current TOMLKit document through its real
    nodes and containers, serializes that document to the shared buffer, and
    immediately rechecks the entire buffer through the shared validator.
    """

    if not path or not all(isinstance(segment, str) and segment for segment in path):
        raise ValueError("path must contain non-empty string segments")
    if value is not None and not isinstance(value, (str, int, float, bool, list)):
        raise TypeError(f"unsupported TOML value type: {type(value).__name__}")
    if isinstance(value, list) and not all(isinstance(item, str) for item in value):
        raise TypeError("list values must contain only strings")
    if (
        draft.settings is None
        or draft.issues
        or draft.document is None
        or draft._validated_text != draft.text
    ):
        return
    document = draft.document
    found, parent, old_item = _lookup_with_parent(document, path)
    mutated = False
    if found:
        if parent is None:
            return
        if value is None:
            try:
                if _is_inline_table_node(parent):
                    _delete_inline_table_value(parent, path[-1], old_item)
                else:
                    del parent[path[-1]]
            except (KeyError, TypeError, AttributeError):
                return
            mutated = True
        elif (
            _TOMLKIT_ARRAY is not None
            and isinstance(old_item, _TOMLKIT_ARRAY)
            and isinstance(value, list)
        ):
            mutated = _edit_array(old_item, value, path)
        else:
            old_value = _unwrap_item(old_item)
            if _values_equal(old_value, value, path):
                return
            _set_mapping_value(parent, path[-1], old_item, value)
            mutated = True
    elif value is not None:
        mutated = _insert_value(document, path, value)
    if not mutated:
        return

    new_text = _preserve_final_newline(draft.text, _serialize_document(document))
    if new_text == draft.text:
        return
    draft.text = new_text
    draft.revision += 1
    draft.dirty = new_text != draft.original_text
    draft.settings = None
    draft.issues = ()
    draft._validated_text = None
    validate_draft(draft)


__all__ = [
    "SettingsDraft",
    "edit_text",
    "edit_value",
    "open_draft",
    "validate_draft",
]
