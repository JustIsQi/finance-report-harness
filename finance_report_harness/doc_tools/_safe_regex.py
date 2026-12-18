"""ReDoS-safe regex validation and bounded search helpers for document tools."""
from __future__ import annotations

import re

MAX_REGEX_LENGTH = 200
DEFAULT_SEARCH_TIMEOUT_SECONDS = 5.0

_BACKREF_RE = re.compile(r"(?<!\\)(?:\\\\)*\\(?:[1-9]|k<)")
_NAMED_BACKREF_RE = re.compile(r"\(\?P=")


def _has_nested_quantifier(pattern: str) -> bool:
    """Detect groups containing a quantifier that are themselves quantified (e.g. `(a+)+`)."""
    n = len(pattern)
    i = 0
    in_char_class = False
    # Stack of [has_quantifier_inside_group]
    group_stack: list[bool] = []

    def _is_quantifier_at(pos: int) -> tuple[bool, int]:
        if pos >= n:
            return False, pos
        ch = pattern[pos]
        if ch in ("+", "*"):
            nxt = pos + 1
            if nxt < n and pattern[nxt] in ("?", "+"):
                nxt += 1
            return True, nxt
        if ch == "{":
            m = re.match(r"\{\d+(?:,\d*)?\}[?+]?", pattern[pos:])
            if m:
                return True, pos + m.end()
        return False, pos

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            group_stack.append(False)
            i += 1
            continue
        if ch == ")":
            inner_has_quant = group_stack.pop() if group_stack else False
            is_q, next_i = _is_quantifier_at(i + 1)
            if is_q:
                if inner_has_quant:
                    return True
                if group_stack:
                    group_stack[-1] = True
                i = next_i
                continue
            if inner_has_quant and group_stack:
                group_stack[-1] = True
            i += 1
            continue
        is_q, next_i = _is_quantifier_at(i)
        if is_q:
            if group_stack:
                group_stack[-1] = True
            i = next_i
            continue
        i += 1
    return False


def validate_regex_pattern(pattern: str, *, max_length: int = MAX_REGEX_LENGTH) -> None:
    """Raise ValueError if `pattern` exceeds length limit or exhibits ReDoS constructs."""
    if not isinstance(pattern, str):
        raise ValueError("Regex pattern must be a string")
    if len(pattern) > max_length:
        raise ValueError(
            f"Regex pattern length ({len(pattern)}) exceeds maximum allowed ({max_length})"
        )
    if _BACKREF_RE.search(pattern) or _NAMED_BACKREF_RE.search(pattern):
        raise ValueError("Regex backreferences are disallowed for safety")
    if _has_nested_quantifier(pattern):
        raise ValueError("Nested quantifiers in regex are disallowed (ReDoS guard)")


def compile_safe_search_pattern(
    query: str,
    *,
    mode: str = "literal",
    flags: int = re.IGNORECASE,
    max_length: int = MAX_REGEX_LENGTH,
) -> re.Pattern[str]:
    """Validate and compile a literal or regex search pattern."""
    if mode not in ("literal", "regex"):
        raise ValueError(f"Unsupported search mode: {mode!r}")
    if mode == "regex":
        validate_regex_pattern(query, max_length=max_length)
        try:
            return re.compile(query, flags)
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern: {exc}") from exc
    return re.compile(re.escape(query), flags)
