from __future__ import annotations

import json

import pytest

from opencode_provider_sync.errors import JsoncError
from opencode_provider_sync.jsonc import (
    Edit,
    apply_edits,
    canonical_dumps,
    detect_indent_unit,
    detect_newline,
    extract_comments,
    loads,
    parse,
    pretty_value,
    semantic_equal,
)


def test_parse_json_document() -> None:
    text = '{"a": 1, "b": [true, false, null, 1.5, "x"], "c": {"d": -2e3}}'
    assert loads(text) == json.loads(text)


def test_parse_jsonc_comments_and_trailing_commas() -> None:
    text = """{
      // line comment
      "$schema": "https://opencode.ai/config.json", // trailing comment
      /* block
         comment */
      "items": [1, 2, 3,],
    }"""
    data = loads(text)
    assert data == {"$schema": "https://opencode.ai/config.json", "items": [1, 2, 3]}


def test_comment_markers_and_trailing_comma_text_inside_strings_are_untouched() -> None:
    text = r'{"a": "http://example.com // not comment /* x */", "b": "value,}", "c": "value,]",}'
    assert loads(text) == {
        "a": "http://example.com // not comment /* x */",
        "b": "value,}",
        "c": "value,]",
    }


def test_node_spans_match_source() -> None:
    text = '{\n  "a": {"b": [1, 2,]},\n}'
    root = parse(text)
    assert root.kind == "object"
    assert text[root.start : root.end] == text
    member = root.members[0]
    assert text[member.start : member.end] == '"a": {"b": [1, 2,]}'
    inner = member.value
    assert inner.kind == "object"
    arr = inner.members[0].value
    assert arr.kind == "array"
    assert [text[item.start : item.end] for item in arr.items] == ["1", "2"]
    assert arr.items[-1].comma is not None
    assert root.trailing_comma is not None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n\t",
        "{",
        '{"a": }',
        '{"a": 1 "b": 2}',
        '{"a": 1,}extra',
        '{"a": "unterminated}',
        '{"a": "bad\\q"}',
        '{"a": "\\u12"}',
        '{"a": "line\nbreak"}',
        "{/* unterminated",
        '{"a": 01}',
        '{"a": 1.}',
        '{"a": 123abc}',
        '{"a": NaN}',
        '{"a": [1,,2]}',
        "{a: 1}",
        '{"a": 1, "a": 2}',
        '{"a": "\x01"}',
    ],
)
def test_invalid_jsonc_raises(text: str) -> None:
    with pytest.raises(JsoncError):
        parse(text)


def test_duplicate_key_error_reports_location() -> None:
    with pytest.raises(JsoncError, match="Duplicate key"):
        parse('{\n  "a": 1,\n  "a": 2\n}')


def test_apply_edits_and_overlap_detection() -> None:
    text = "0123456789"
    assert apply_edits(text, [Edit(1, 3, "ab"), Edit(7, 8, "X")]) == "0ab3456X89"
    with pytest.raises(ValueError):
        apply_edits(text, [Edit(1, 4, "a"), Edit(3, 5, "b")])
    with pytest.raises(ValueError):
        apply_edits(text, [Edit(5, 4, "a")])


def test_pretty_value_formatting_and_inline_arrays() -> None:
    value = {"id": "Provider: X", "body": {"provider": {"only": ["a/b"], "allow_fallbacks": False}}}
    rendered = pretty_value(value, "  ", "\n", "")
    assert rendered == (
        "{\n"
        '  "id": "Provider: X",\n'
        '  "body": {\n'
        '    "provider": {\n'
        '      "only": ["a/b"],\n'
        '      "allow_fallbacks": false\n'
        "    }\n"
        "  }\n"
        "}"
    )
    assert pretty_value({}, "  ", "\n", "") == "{}"
    assert pretty_value([], "  ", "\n", "") == "[]"
    assert pretty_value({"a": [1, 2]}, "\t", "\r\n", "  ") == '{\r\n  \t"a": [1, 2]\r\n  }'


def test_extract_comments_ignores_strings() -> None:
    segment = ' "a // not" // yes\n /* block */ "b /* not */" // tail'
    assert extract_comments(segment) == ["// yes", "/* block */", "// tail"]


def test_detect_newline_and_indent() -> None:
    assert detect_newline("a\r\nb\r\n") == "\r\n"
    assert detect_newline("a\nb\n") == "\n"
    assert detect_indent_unit('{\n  "a": {\n    "b": 1\n  }\n}') == "  "
    assert detect_indent_unit('{\n\t"a": 1\n}') == "\t"
    assert detect_indent_unit("{}") == "  "


def test_semantic_equal_and_canonical_dumps() -> None:
    assert semantic_equal({"b": 1, "a": 2}, {"a": 2, "b": 1})
    assert not semantic_equal({"a": 1}, {"a": 2})
    assert canonical_dumps({"b": 1, "a": 2}) == '{"a":2,"b":1}'
