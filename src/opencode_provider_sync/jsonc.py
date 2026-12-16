"""Span-preserving JSONC parser and formatting helpers.

Supports comments (``//`` and ``/* ... */``), trailing commas and standard JSON
strings. Every AST node records exact character offsets in the source text so
callers can make surgical edits without re-serializing the whole file.

No regular expressions are used to parse JSONC and nothing is ever evaluated.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .errors import JsoncError

_WHITESPACE = " \t\r\n"
_NUMBER_RE = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")
_HEX = set("0123456789abcdefABCDEF")
_ESCAPES = {'"', "\\", "/", "b", "f", "n", "r", "t"}


@dataclass(frozen=True)
class Token:
    kind: str
    value: Any
    start: int
    end: int


@dataclass
class Member:
    key: str
    key_start: int
    key_end: int
    value: Node
    start: int
    end: int
    comma: Token | None = None


@dataclass
class Node:
    kind: str  # object | array | string | number | boolean | null
    start: int
    end: int
    value: Any = None
    members: list[Member] = field(default_factory=list)
    items: list[Node] = field(default_factory=list)
    comma: Token | None = None  # for array items: comma token that follows this item
    trailing_comma: Token | None = None  # for objects: trailing comma token after last member


def _line_col(text: str, pos: int) -> tuple[int, int]:
    line = text.count("\n", 0, pos) + 1
    last_nl = text.rfind("\n", 0, pos)
    col = pos - last_nl
    return line, col


def _error(text: str, pos: int, message: str) -> JsoncError:
    line, col = _line_col(text, pos)
    return JsoncError(f"{message} at line {line}, column {col}")


class _Lexer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 0

    def _skip_trivia(self) -> None:
        text = self.text
        n = self.n
        while self.pos < n:
            ch = text[self.pos]
            if ch in _WHITESPACE:
                self.pos += 1
                continue
            if ch == "/" and self.pos + 1 < n:
                nxt = text[self.pos + 1]
                if nxt == "/":
                    self.pos += 2
                    while self.pos < n and text[self.pos] not in "\r\n":
                        self.pos += 1
                    continue
                if nxt == "*":
                    start = self.pos
                    end = text.find("*/", self.pos + 2)
                    if end == -1:
                        raise _error(text, start, "Unterminated block comment")
                    self.pos = end + 2
                    continue
            break

    def next_token(self) -> Token:
        self._skip_trivia()
        text = self.text
        n = self.n
        start = self.pos
        if start >= n:
            return Token("EOF", None, n, n)
        ch = text[start]

        if ch == "{":
            self.pos += 1
            return Token("LBRACE", "{", start, self.pos)
        if ch == "}":
            self.pos += 1
            return Token("RBRACE", "}", start, self.pos)
        if ch == "[":
            self.pos += 1
            return Token("LBRACKET", "[", start, self.pos)
        if ch == "]":
            self.pos += 1
            return Token("RBRACKET", "]", start, self.pos)
        if ch == ":":
            self.pos += 1
            return Token("COLON", ":", start, self.pos)
        if ch == ",":
            self.pos += 1
            return Token("COMMA", ",", start, self.pos)

        if ch == '"':
            return self._read_string()

        match = _NUMBER_RE.match(text, start)
        if match is not None:
            raw = match.group(0)
            end = match.end()
            # A number immediately followed by an identifier character is invalid.
            if end < n and (text[end].isalnum() or text[end] in "._"):
                raise _error(text, start, "Invalid number literal")
            self.pos = end
            number_value: Any
            if any(c in raw for c in ".eE"):
                number_value = float(raw)
                if number_value != number_value or number_value in (float("inf"), float("-inf")):
                    raise _error(text, start, "Number out of range")
            else:
                number_value = int(raw)
            return Token("NUMBER", number_value, start, end)

        for word, kind, literal_value in (
            ("true", "TRUE", True),
            ("false", "FALSE", False),
            ("null", "NULL", None),
        ):
            if text.startswith(word, start):
                end = start + len(word)
                if end < n and (text[end].isalnum() or text[end] == "_"):
                    raise _error(text, start, f"Unexpected token starting with {word!r}")
                self.pos = end
                return Token(kind, literal_value, start, end)

        raise _error(text, start, f"Unexpected character {ch!r}")

    def _read_string(self) -> Token:
        text = self.text
        n = self.n
        start = self.pos
        i = start + 1
        while i < n:
            ch = text[i]
            if ch == '"':
                raw = text[start : i + 1]
                try:
                    value = json.loads(raw)
                except (ValueError, TypeError) as exc:
                    raise _error(text, start, f"Invalid string literal: {exc}") from None
                self.pos = i + 1
                return Token("STRING", value, start, self.pos)
            if ch in "\r\n":
                raise _error(text, start, "Unterminated string literal")
            if ord(ch) < 0x20:
                raise _error(text, i, "Unescaped control character in string")
            if ch == "\\":
                if i + 1 >= n:
                    raise _error(text, start, "Unterminated string escape")
                esc = text[i + 1]
                if esc in _ESCAPES:
                    i += 2
                    continue
                if esc == "u":
                    hex_part = text[i + 2 : i + 6]
                    if len(hex_part) != 4 or any(c not in _HEX for c in hex_part):
                        raise _error(text, i, "Invalid unicode escape")
                    i += 6
                    continue
                raise _error(text, i, "Invalid escape sequence")
            i += 1
        raise _error(text, start, "Unterminated string literal")


class _Parser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.lexer = _Lexer(text)
        self.tok = self.lexer.next_token()

    def advance(self) -> Token:
        current = self.tok
        self.tok = self.lexer.next_token()
        return current

    def parse_document(self) -> Node:
        node = self.parse_value()
        if self.tok.kind != "EOF":
            raise _error(self.text, self.tok.start, "Unexpected trailing content")
        return node

    def parse_value(self) -> Node:
        tok = self.tok
        if tok.kind == "LBRACE":
            return self.parse_object()
        if tok.kind == "LBRACKET":
            return self.parse_array()
        if tok.kind == "STRING":
            self.advance()
            return Node("string", tok.start, tok.end, value=tok.value)
        if tok.kind == "NUMBER":
            self.advance()
            return Node("number", tok.start, tok.end, value=tok.value)
        if tok.kind in ("TRUE", "FALSE"):
            self.advance()
            return Node("boolean", tok.start, tok.end, value=tok.value)
        if tok.kind == "NULL":
            self.advance()
            return Node("null", tok.start, tok.end, value=None)
        raise _error(self.text, tok.start, "Expected a JSON value")

    def parse_object(self) -> Node:
        open_tok = self.advance()  # {
        node = Node("object", open_tok.start, open_tok.end)
        seen: set[str] = set()
        if self.tok.kind == "RBRACE":
            close = self.advance()
            node.end = close.end
            return node
        while True:
            if self.tok.kind != "STRING":
                raise _error(self.text, self.tok.start, "Expected string key")
            key_tok = self.advance()
            key = key_tok.value
            if key in seen:
                raise _error(self.text, key_tok.start, f"Duplicate key {key!r}")
            seen.add(key)
            if self.tok.kind != "COLON":
                raise _error(self.text, self.tok.start, "Expected ':' after key")
            self.advance()
            value = self.parse_value()
            member = Member(
                key=key,
                key_start=key_tok.start,
                key_end=key_tok.end,
                value=value,
                start=key_tok.start,
                end=value.end,
            )
            node.members.append(member)
            if self.tok.kind == "COMMA":
                comma = self.advance()
                member.comma = comma
                if self.tok.kind == "RBRACE":
                    node.trailing_comma = comma
                    close = self.advance()
                    node.end = close.end
                    return node
                continue
            if self.tok.kind == "RBRACE":
                close = self.advance()
                node.end = close.end
                return node
            raise _error(self.text, self.tok.start, "Expected ',' or '}' in object")

    def parse_array(self) -> Node:
        open_tok = self.advance()  # [
        node = Node("array", open_tok.start, open_tok.end)
        if self.tok.kind == "RBRACKET":
            close = self.advance()
            node.end = close.end
            return node
        while True:
            item = self.parse_value()
            node.items.append(item)
            if self.tok.kind == "COMMA":
                comma = self.advance()
                item.comma = comma
                if self.tok.kind == "RBRACKET":
                    close = self.advance()
                    node.end = close.end
                    return node
                continue
            if self.tok.kind == "RBRACKET":
                close = self.advance()
                node.end = close.end
                return node
            raise _error(self.text, self.tok.start, "Expected ',' or ']' in array")


def parse(text: str) -> Node:
    """Parse JSONC text into an AST. Raises ``JsoncError`` on syntax errors."""
    if text.startswith("\ufeff"):
        # Normally removed during decoding, but tolerate a leftover BOM character.
        text = text[1:]
    if not text.strip():
        raise JsoncError("Configuration is empty")
    return _Parser(text).parse_document()


def loads(text: str) -> Any:
    """Parse JSONC text and return plain Python values."""
    return node_to_python(parse(text))


def node_to_python(node: Node) -> Any:
    if node.kind == "object":
        return {member.key: node_to_python(member.value) for member in node.members}
    if node.kind == "array":
        return [node_to_python(item) for item in node.items]
    return node.value


def canonical_dumps(value: Any) -> str:
    """Canonical JSON used only for semantic comparison (never for file output)."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def semantic_equal(left: Any, right: Any) -> bool:
    try:
        return canonical_dumps(left) == canonical_dumps(right)
    except (TypeError, ValueError):
        return False


def find_member(obj: Node, key: str) -> Member | None:
    if obj.kind != "object":
        return None
    for member in obj.members:
        if member.key == key:
            return member
    return None


def find_path(root: Node, path: Sequence[str]) -> Node | None:
    """Return the node at an object-key path, or None if any step is missing."""
    current: Node | None = root
    for key in path:
        if current is None:
            return None
        member = find_member(current, key)
        if member is None:
            return None
        current = member.value
    return current


def detect_newline(text: str, default: str | None = None) -> str:
    if "\r\n" in text:
        return "\r\n"
    if "\n" in text:
        return "\n"
    if default is not None:
        return default
    import os

    return "\r\n" if os.name == "nt" else "\n"


def detect_indent_unit(text: str) -> str:
    """Detect the dominant indentation unit of a JSONC document."""
    tab_indented = False
    space_counts: list[int] = []
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        if not stripped or stripped == line:
            continue
        leading = line[: len(line) - len(stripped)]
        if leading.startswith("\t"):
            tab_indented = True
        elif leading and len(space_counts) < 50:
            space_counts.append(len(leading))
    if tab_indented:
        return "\t"
    positive = [c for c in space_counts if 1 <= c <= 8]
    if positive:
        return " " * min(positive)
    return "  "


def line_indent(text: str, pos: int) -> str:
    """Return leading whitespace of the line containing ``pos``."""
    line_start = text.rfind("\n", 0, pos) + 1
    i = line_start
    while i < len(text) and text[i] in " \t":
        i += 1
    return text[line_start:i]


def pretty_value(
    value: Any,
    indent_unit: str = "  ",
    newline: str = "\n",
    base_indent: str = "",
    *,
    inline_simple_arrays: bool = True,
) -> str:
    """Serialize a JSON value with readable formatting. ``base_indent`` is the
    indentation of the line on which the value starts."""
    if isinstance(value, dict):
        if not value:
            return "{}"
        child = base_indent + indent_unit
        parts: list[str] = []
        for key, item in value.items():
            key_text = json.dumps(str(key), ensure_ascii=False)
            rendered = pretty_value(
                item,
                indent_unit,
                newline,
                child,
                inline_simple_arrays=inline_simple_arrays,
            )
            parts.append(f"{child}{key_text}: {rendered}")
        return "{" + newline + ("," + newline).join(parts) + newline + base_indent + "}"
    if isinstance(value, (list, tuple)):
        if not value:
            return "[]"
        if (
            inline_simple_arrays
            and len(value) <= 12
            and all(not isinstance(item, (dict, list, tuple)) for item in value)
        ):
            return "[" + ", ".join(_scalar_json(item) for item in value) + "]"
        child = base_indent + indent_unit
        parts = [
            child
            + pretty_value(
                item,
                indent_unit,
                newline,
                child,
                inline_simple_arrays=inline_simple_arrays,
            )
            for item in value
        ]
        return "[" + newline + ("," + newline).join(parts) + newline + base_indent + "]"
    return _scalar_json(value)


def _scalar_json(value: Any) -> str:
    if value is None or isinstance(value, (str, bool, int, float)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    raise TypeError(f"Unsupported value type for JSON serialization: {type(value).__name__}")


@dataclass(frozen=True)
class Edit:
    start: int
    end: int
    replacement: str


def apply_edits(text: str, edits: Sequence[Edit]) -> str:
    """Apply non-overlapping edits to text (offsets refer to the original text)."""
    ordered = sorted(edits, key=lambda e: (e.start, e.end))
    previous_end = -1
    for edit in ordered:
        if edit.start < 0 or edit.end < edit.start or edit.end > len(text):
            raise ValueError("Edit range is outside the document")
        if edit.start < previous_end:
            raise ValueError("Overlapping edits")
        previous_end = edit.end
    parts: list[str] = []
    cursor = 0
    for edit in ordered:
        parts.append(text[cursor : edit.start])
        parts.append(edit.replacement)
        cursor = edit.end
    parts.append(text[cursor:])
    return "".join(parts)


def extract_comments(segment: str) -> list[str]:
    """Extract raw comments from a JSONC text fragment, ignoring string contents."""
    comments: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == '"':
            i += 1
            while i < n:
                if segment[i] == "\\":
                    i += 2
                    continue
                if segment[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = segment[i + 1]
            if nxt == "/":
                end = i + 2
                while end < n and segment[end] not in "\r\n":
                    end += 1
                comments.append(segment[i:end].rstrip())
                i = end
                continue
            if nxt == "*":
                end = segment.find("*/", i + 2)
                if end == -1:
                    comments.append(segment[i:].rstrip())
                    break
                comments.append(segment[i : end + 2])
                i = end + 2
                continue
        i += 1
    return comments


def slices_outside_spans(
    text: str, start: int, end: int, keep_spans: Iterable[tuple[int, int]]
) -> list[str]:
    """Return slices of text[start:end] that lie outside the sorted ``keep_spans``."""
    spans = sorted((max(start, s), min(end, e)) for s, e in keep_spans if e > start and s < end)
    result: list[str] = []
    cursor = start
    for s, e in spans:
        if s > cursor:
            result.append(text[cursor:s])
        cursor = max(cursor, e)
    if cursor < end:
        result.append(text[cursor:end])
    return result
