"""Contract schemas and the JSON Schema validator, ported from lib/schema.js.

lib/schema.js implements only the keywords the contract files use. This module keeps that
behaviour and runs it on the `jsonschema` package. Each keyword in the contract files gets a
keyword function registered with `jsonschema`. The messages are the Chinese strings from
lib/schema.js, because they reach users and the model on retry.

Error format: `<path>: <message>`. The path starts at `$` (or the `path` argument) and adds
`.key` for object keys and `[index]` for array items.

Differences from lib/schema.js:
* Error order. JS walks the instance's keys in the instance's order. `properties` here walks
  the schema's order. The set of errors is the same, and their order can differ.
* Early return. JS stops checking a node as soon as its `type` fails. Every keyword except
  `type` is wrapped with the same check, so a node with a type mismatch reports only that.
"""

from __future__ import annotations

import functools
import json
import math
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from jsonschema.validators import extend

from app.contracts.jsfmt import (
    is_js_integer,
    is_js_number,
    js_json,
    js_str,
    show_json,
    strict_equal,
    utf16_length,
)

# app/contracts/schema.py -> parents[2] is the repo root. The JS code reads ../contracts from lib/.
REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = REPO_ROOT / "contracts"


def _load(name: str) -> dict[str, Any]:
    return json.loads((CONTRACTS_DIR / name).read_text(encoding="utf-8"))


SCENE_SCHEMA: dict[str, Any] = _load("mechanical-scene.schema.json")
PLAN_SCHEMA: dict[str, Any] = _load("cad-plan.schema.json")
REPAIR_SCHEMA: dict[str, Any] = _load("cad-repair.schema.json")
REVIEW_SCHEMA: dict[str, Any] = _load("cad-review.schema.json")
# lib/contracts.js exports the `tools` table of cad-tools.json, not the whole file.
CAD_TOOLS: dict[str, dict[str, Any]] = _load("cad-tools.json")["tools"]


def js_type_of(value: Any) -> str:
    """typeOf() in lib/schema.js. Integral numbers report as 'integer', other numbers as 'number'."""
    if value is None:
        return "null"
    if isinstance(value, list):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if is_js_number(value):
        return "integer" if is_js_integer(value) else "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    return "undefined"


def js_matches_type(value: Any, type_name: str) -> bool:
    """matchesType() in lib/schema.js. 'number' excludes NaN and infinity. 'integer' is Number.isInteger."""
    if type_name == "number":
        return is_js_number(value) and math.isfinite(value)
    if type_name == "integer":
        return is_js_integer(value)
    return js_type_of(value) == type_name


def _js_pattern(pattern: str) -> str:
    # JS `$` without the m flag matches only at the end of the string. Python `$` also matches
    # before a trailing newline, so an unescaped `$` becomes `\Z`.
    return re.sub(r"(?<!\\)\$", r"\\Z", pattern)


def _kw_type(validator: Any, expected: str, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if not js_matches_type(instance, expected):
        yield ValidationError(f"类型应为 {expected}，实际是 {js_type_of(instance)}")


def _kw_enum(validator: Any, allowed: list[Any], instance: Any, schema: Any) -> Iterator[ValidationError]:
    if not any(strict_equal(option, instance) for option in allowed):
        options = " / ".join(js_str(o) for o in allowed)
        yield ValidationError(f"必须是 {options} 之一，实际是 {show_json(instance)}")


def _kw_min_length(validator: Any, minimum: int, instance: Any, schema: Any) -> Iterator[ValidationError]:
    # JS string length counts UTF-16 code units.
    if isinstance(instance, str) and utf16_length(instance) < minimum:
        yield ValidationError(f"长度不能小于 {js_str(minimum)}")


def _kw_pattern(validator: Any, pattern: str, instance: Any, schema: Any) -> Iterator[ValidationError]:
    # JS new RegExp(pattern).test(value): an unanchored search, with \d and \w as ASCII.
    if isinstance(instance, str) and not re.search(_js_pattern(pattern), instance, re.ASCII):
        yield ValidationError(f"格式不符合 {pattern}")


def _kw_minimum(validator: Any, minimum: float, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if is_js_number(instance) and instance < minimum:
        yield ValidationError(f"不能小于 {js_str(minimum)}")


def _kw_maximum(validator: Any, maximum: float, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if is_js_number(instance) and instance > maximum:
        yield ValidationError(f"不能大于 {js_str(maximum)}")


def _kw_exclusive_minimum(validator: Any, bound: float, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if is_js_number(instance) and instance <= bound:
        yield ValidationError(f"必须大于 {js_str(bound)}")


def _kw_min_items(validator: Any, minimum: int, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if isinstance(instance, list) and len(instance) < minimum:
        yield ValidationError(f"至少要有 {js_str(minimum)} 项")


def _kw_max_items(validator: Any, maximum: int, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if isinstance(instance, list) and len(instance) > maximum:
        yield ValidationError(f"最多 {js_str(maximum)} 项")


def _kw_unique_items(validator: Any, unique: bool, instance: Any, schema: Any) -> Iterator[ValidationError]:
    # JS compares items by JSON.stringify, so key order matters and 1 equals 1.0.
    if unique and isinstance(instance, list):
        keys = [js_json(item) for item in instance]
        if len(set(keys)) != len(keys):
            yield ValidationError("不能有重复项")


def _kw_items(validator: Any, items: dict[str, Any], instance: Any, schema: Any) -> Iterator[ValidationError]:
    if isinstance(instance, list):
        for index, item in enumerate(instance):
            yield from validator.descend(item, items, path=index)


def _kw_min_properties(validator: Any, minimum: int, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if isinstance(instance, dict) and len(instance) < minimum:
        yield ValidationError(f"至少要有 {js_str(minimum)} 个字段")


def _kw_required(validator: Any, required: list[str], instance: Any, schema: Any) -> Iterator[ValidationError]:
    if isinstance(instance, dict):
        for key in required:
            if key not in instance:
                yield ValidationError(f"缺少必填字段 {key}")


def _kw_properties(validator: Any, properties: dict[str, Any], instance: Any, schema: Any) -> Iterator[ValidationError]:
    if isinstance(instance, dict):
        for key, sub_schema in properties.items():
            if key in instance:
                yield from validator.descend(instance[key], sub_schema, path=key)


def _kw_additional_properties(validator: Any, additional: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if not isinstance(instance, dict):
        return
    declared = schema.get("properties", {})
    for key, child in instance.items():
        if key in declared:
            continue
        if additional is False:
            yield ValidationError(f"不允许的字段 {key}")
        elif isinstance(additional, dict):
            yield from validator.descend(child, additional, path=key)


def _guard_by_type(keyword: Callable[..., Iterator[ValidationError]]) -> Callable[..., Iterator[ValidationError]]:
    """lib/schema.js returns at once when the node's `type` does not match. Keywords other than
    `type` are skipped in that case, so a node with a wrong type reports only the type error."""

    @functools.wraps(keyword)
    def guarded(validator: Any, value: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
        if "type" in schema and not js_matches_type(instance, schema["type"]):
            return iter(())
        return keyword(validator, value, instance, schema)

    return guarded


# Keywords not listed (title, description, $id, ...) are annotations and are ignored, as in JS.
_VALIDATOR_CLASS = extend(
    Draft202012Validator,
    validators={
        "type": _kw_type,
        **{
            name: _guard_by_type(fn)
            for name, fn in {
                "enum": _kw_enum,
                "minLength": _kw_min_length,
                "pattern": _kw_pattern,
                "minimum": _kw_minimum,
                "maximum": _kw_maximum,
                "exclusiveMinimum": _kw_exclusive_minimum,
                "minItems": _kw_min_items,
                "maxItems": _kw_max_items,
                "uniqueItems": _kw_unique_items,
                "items": _kw_items,
                "minProperties": _kw_min_properties,
                "required": _kw_required,
                "properties": _kw_properties,
                "additionalProperties": _kw_additional_properties,
            }.items()
        },
    },
)


def _suffix(path: Any) -> str:
    return "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in path)


def validate(schema: dict[str, Any], value: Any, path: str = "$") -> list[str]:
    """Port of validate(schema, value, path) in lib/schema.js. Returns [] when value is valid."""
    validator = _VALIDATOR_CLASS(schema)
    return [f"{path}{_suffix(err.absolute_path)}: {err.message}" for err in validator.iter_errors(value)]
