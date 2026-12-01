"""JavaScript value semantics that lib/contracts.js depends on.

The JS source relies on language rules that Python does not share. Each helper here
reproduces one rule:

* `undefined` vs `null`: MISSING is JS `undefined` (an absent property). None is JS `null`.
  `prop(obj, key)` returns MISSING for an absent key. `coalesce` implements `??`, which
  treats both MISSING and None as nullish.
* Truthiness: `js_truthy` implements `!!x`. A Python empty dict is falsy, but a JS object is
  always truthy, so `if (x)` must not be written as `if x:` for dicts or lists.
* Strict equality: `strict_equal` implements `===` (no 1 == true coercion in JS).
  `object_is` implements `Object.is`, which separates +0 and -0 and equates NaN.
* Number text: `js_str` implements `${x}` in a template string, which follows
  Number::toString (1800.0 prints "1800", 1e-7 prints "1e-7").
* `js_json` implements JSON.stringify, which `same_value` and `uniqueItems` use for equality.
  It is key-order sensitive, and it drops undefined object properties.
"""

from __future__ import annotations

import json
import math
from decimal import Decimal
from typing import Any


class _Missing:
    """JS `undefined`. A singleton, so `is MISSING` is the test."""

    _instance: _Missing | None = None

    def __new__(cls) -> _Missing:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "undefined"

    def __bool__(self) -> bool:
        return False


MISSING: Any = _Missing()


def prop(obj: Any, key: str) -> Any:
    """`obj.key` in JS. MISSING when the key is absent or obj is not a dict."""
    if isinstance(obj, dict) and key in obj:
        return obj[key]
    return MISSING


def nullish(value: Any) -> bool:
    """`value == null` in JS: true for null (None) and undefined (MISSING)."""
    return value is MISSING or value is None


def coalesce(value: Any, fallback: Any) -> Any:
    """`value ?? fallback`."""
    return fallback if nullish(value) else value


def js_truthy(value: Any) -> bool:
    """`!!value` in JS. Falsy: undefined, null, false, 0, NaN, and the empty string.
    Everything else is truthy, including empty objects and empty arrays."""
    if nullish(value):
        return False
    if isinstance(value, bool):
        return value
    if is_js_number(value):
        return value != 0 and not math.isnan(value)
    if isinstance(value, str):
        return len(value) > 0
    return True


def is_js_number(value: Any) -> bool:
    """`typeof value === 'number'`. Python bool is an int subclass, so it is excluded."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_js_integer(value: Any) -> bool:
    """`Number.isInteger(value)`. A JSON value such as 2.0 is an integer in JS."""
    return is_js_number(value) and math.isfinite(value) and float(value).is_integer()


def strict_equal(a: Any, b: Any) -> bool:
    """`a === b`. Numbers, strings and booleans compare by value; everything else by identity."""
    if is_js_number(a) and is_js_number(b):
        return a == b
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, bool) and isinstance(b, bool):
        return a == b
    return a is b


def object_is(a: Any, b: Any) -> bool:
    """`Object.is(a, b)`. Differs from === for NaN (equal) and for +0 / -0 (different)."""
    if is_js_number(a) and is_js_number(b):
        if math.isnan(a) and math.isnan(b):
            return True
        if a == 0 and b == 0:
            return math.copysign(1, a) == math.copysign(1, b)
        return a == b
    return strict_equal(a, b)


def js_number(value: Any) -> str:
    """Number::toString(value). Uses the ECMAScript rule for when to switch to exponent form."""
    x = float(value)
    if math.isnan(x):
        return "NaN"
    if math.isinf(x):
        return "Infinity" if x > 0 else "-Infinity"
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    # repr() gives the shortest round-trip digits, the same digits JS uses.
    _, digits, exponent = Decimal(repr(abs(x))).as_tuple()
    s = "".join(map(str, digits))
    stripped = s.rstrip("0")
    exponent += len(s) - len(stripped)
    s = stripped or "0"
    k = len(s)
    n = k + exponent  # value = s * 10 ** (n - k)
    if k <= n <= 21:
        body = s + "0" * (n - k)
    elif 0 < n <= 21:
        body = s[:n] + "." + s[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + s
    else:
        e = n - 1
        mantissa = s if k == 1 else s[0] + "." + s[1:]
        body = f"{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + body


def js_str(value: Any) -> str:
    """Text of `${value}` in a JS template string."""
    if value is MISSING:
        return "undefined"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if is_js_number(value):
        return js_number(value)
    if isinstance(value, list):
        # Array.prototype.toString: join with ",", and null or undefined items print as empty.
        return ",".join("" if nullish(v) else js_str(v) for v in value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def js_json(value: Any) -> str | None:
    """JSON.stringify(value). Returns None where JS returns undefined (MISSING).

    Matches JS for the value kinds in plans: no whitespace, keys in insertion order,
    undefined object properties dropped, undefined array items written as null,
    non-finite numbers written as null.
    """
    if value is MISSING:
        return None
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if is_js_number(value):
        return js_number(value) if math.isfinite(value) else "null"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(js_json(v) or "null" for v in value) + "]"
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            text = js_json(v)
            if text is not None:
                parts.append(json.dumps(k, ensure_ascii=False) + ":" + text)
        return "{" + ",".join(parts) + "}"
    return json.dumps(value, ensure_ascii=False)


def show_json(value: Any) -> str:
    """`${JSON.stringify(value)}` in a template. undefined prints as the word 'undefined'."""
    text = js_json(value)
    return "undefined" if text is None else text


def same_value(a: Any, b: Any) -> bool:
    """sameValue() in lib/contracts.js: JSON.stringify(a) === JSON.stringify(b)."""
    return js_json(a) == js_json(b)


def utf16_length(text: str) -> int:
    """String.prototype.length, which counts UTF-16 code units. Python len() counts code points."""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def js_round(value: float) -> int:
    """Math.round. Halves round toward +Infinity. Python round() rounds halves to even."""
    return math.floor(value + 0.5)
